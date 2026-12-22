"""Demand-counted scope subscriptions with bounded latest-frame delivery."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Generic, TypeVar, overload

from .models import (
    Coverage,
    FollowView,
    GrantedSubscription,
    GrantedView,
    NativeFrame,
    RenderedFrame,
    RenderRequest,
    RequestState,
    Resolution,
    ResumableScopeSource,
    ScopeDemand,
    ScopeLevels,
    ScopeSample,
    ScopeSourcePlugin,
    ScopeTarget,
    ScopeWireFrame,
    SourceCapabilities,
    Subscription,
    View,
    ViewRenderingSource,
    intersect_coverage,
)
from .resample import max_hold

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScopeHealth:
    last_frame_at: float | None = None
    last_pixels_at: float | None = None
    out_of_range: bool = False
    coverage: Coverage | None = None
    # The first usable wire frame since registration or explicit restart.
    first_pixels_seq: int | None = None


@dataclass
class _Source:
    plugin: ScopeSourcePlugin
    on_demand: Callable[[ScopeDemand], Awaitable[None]] | None = None
    retry_interval: float | None = None
    renderer: ViewRenderingSource | None = None
    unsubscribe_render: Callable[[], None] | None = None
    renders_ready: bool = False
    retry_task: asyncio.Task[None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    clients: set[HubSubscription | NativeScopeSubscription] = field(default_factory=set)
    unsubscribe: Callable[[], None] | None = None
    stop_pending: bool = False
    generation: int = 0
    sequences: dict[int | None, int] = field(default_factory=dict)
    health: dict[int | None, ScopeHealth] = field(default_factory=dict)


async def _finish(operation: Awaitable[None]) -> None:
    task = asyncio.ensure_future(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


_Delivery = TypeVar("_Delivery")


class _Subscription(Generic[_Delivery]):
    def __init__(
        self,
        hub: ScopeHub,
        source: _Source,
        max_fps: float,
    ) -> None:
        self._hub = hub
        self._source = source
        self._max_fps = max_fps
        self._ready = asyncio.Event()
        self._latest: _Delivery | None = None
        self._pending: _Delivery | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._last_delivery: float | None = None
        self._closed = False

    async def _take(self) -> _Delivery:
        while not self._closed:
            await self._ready.wait()
            if self._latest is not None:
                data, self._latest = self._latest, None
                self._ready.clear()
                return data
        raise StopAsyncIteration

    def _offer(self, data: _Delivery) -> None:
        if self._closed or self._max_fps == 0:
            return
        self._pending = data
        now = self._hub._loop.time()
        delay = (
            0
            if self._last_delivery is None
            else max(0, self._last_delivery + 1 / self._max_fps - now)
        )
        if delay == 0:
            self._deliver()
        elif self._timer is None:
            self._timer = self._hub._loop.call_later(delay, self._deliver)

    def _deliver(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._closed or self._pending is None:
            return
        self._latest, self._pending = self._pending, None
        self._last_delivery = self._hub._loop.time()
        self._ready.set()

    def _discard(self) -> None:
        self._closed = True
        self._clear_frames()
        self._ready.set()

    def _clear_frames(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._latest = self._pending = None
        self._last_delivery = None
        self._ready.clear()


class HubSubscription(_Subscription[tuple[GrantedSubscription, bytes]]):
    def __init__(
        self,
        hub: ScopeHub,
        source: _Source,
        request: Subscription,
        granted: GrantedSubscription,
        resolution: Resolution,
    ) -> None:
        super().__init__(hub, source, granted.max_fps)
        self._request = request
        self.granted = granted
        self._canonical_view = granted.view
        self._view_resolution = resolution == "view"
        self._render_request = (
            RenderRequest(request.view, granted.width)
            if source.renderer is not None and granted.max_fps > 0
            else None
        )
        self._has_rendered = False

    def _clear_render_frames(self) -> None:
        self._has_rendered = False
        self._latest = self._pending = None
        self._ready.clear()

    async def receive(self) -> bytes:
        return (await self.receive_delivery())[1]

    async def receive_delivery(self) -> tuple[GrantedSubscription, bytes]:
        return await self._take()

    async def close(self) -> None:
        await _finish(self._hub._unsubscribe(self))


class NativeScopeSubscription(_Subscription[ScopeSample]):
    def __init__(
        self, hub: ScopeHub, source: _Source, target: ScopeTarget, max_fps: float
    ) -> None:
        super().__init__(hub, source, max_fps)
        self._target = target

    async def receive(self) -> ScopeSample:
        return await self._take()

    async def close(self) -> None:
        await _finish(self._hub._unsubscribe(self))


def _request_state(source: _Source, request: Subscription) -> RequestState | None:
    """The new grant's request state; None when the client sent no seq.

    A passive (maxFps 0) request performs no view action and receives no
    frames, so it is settled at grant time: nothing could settle it later.
    """
    if request.request_seq is None:
        return None
    if request.max_fps == 0:
        return "settled"
    return "settled" if source.plugin.view_settled(request.receiver) else "pending"


class ScopeHub:
    def __init__(
        self,
        *,
        encoder: Callable[[ScopeWireFrame], bytes],
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._encoder = encoder
        self._loop = loop if loop is not None else asyncio.get_running_loop()
        self._sources: dict[str, _Source] = {}

    def register(
        self,
        source_id: str,
        plugin: ScopeSourcePlugin,
        *,
        on_demand: Callable[[ScopeDemand], Awaitable[None]] | None = None,
        retry_interval: float | None = None,
    ) -> None:
        if source_id in self._sources:
            raise ValueError(f"duplicate scope source: {source_id}")
        renderer = plugin if isinstance(plugin, ViewRenderingSource) else None
        self._sources[source_id] = _Source(plugin, on_demand, retry_interval, renderer)

    async def restart(self, source_id: str, configure: Callable[[], None]) -> None:
        """Reconfigure under the source lock and retain its subscriptions."""
        source = self._sources[source_id]

        async def transition() -> None:
            demanded = any(client._max_fps > 0 for client in source.clients)
            try:
                try:
                    self._detach(source)
                finally:
                    source.health.clear()
                    for client in source.clients:
                        client._clear_frames()
                        if isinstance(client, HubSubscription):
                            client._has_rendered = False
                    await self._stop(source)
                configure()
                if demanded:
                    await self._start(source_id, source)
            except Exception:
                if demanded:
                    self._schedule_retry(source_id, source)
                raise

        async with source.lock:
            await _finish(transition())

    def capabilities(self, source_id: str) -> SourceCapabilities:
        return self._sources[source_id].plugin.capabilities()

    def source_ids(self) -> tuple[str, ...]:
        return tuple(self._sources)

    def health(self, source_id: str, receiver: int | None = None) -> ScopeHealth:
        return self._sources[source_id].health.get(receiver, ScopeHealth())

    @overload
    async def subscribe(
        self, request: Subscription, *, apply_width: bool = True
    ) -> HubSubscription: ...

    @overload
    async def subscribe(self, request: ScopeTarget) -> NativeScopeSubscription: ...

    async def subscribe(
        self, request: Subscription | ScopeTarget, *, apply_width: bool = True
    ) -> HubSubscription | NativeScopeSubscription:
        source = self._sources[request.source_id]
        async with source.lock:
            caps = source.plugin.capabilities()
            if request.receiver not in caps.receivers:
                raise ValueError("receiver is not supported by this source")
            positive = isinstance(request, ScopeTarget) or request.max_fps > 0
            first = positive and not any(
                client._max_fps > 0 for client in source.clients
            )
            try:
                if first:
                    try:
                        await self._start(request.source_id, source)
                    except Exception:
                        if source.retry_interval is None:
                            raise
                subscription: HubSubscription | NativeScopeSubscription
                if isinstance(request, ScopeTarget):
                    # MAIN needs no view change. SUB acquires dual output as a WS
                    # follow does. apply_width=False leaves the radio's span as-is.
                    if (
                        source.plugin.kind == "radio"
                        and request.receiver is not None
                        and request.receiver > 0
                        and caps.span_choices_hz
                    ):
                        await source.plugin.set_view(
                            FollowView("vfo", caps.span_choices_hz[0]),
                            request.receiver,
                            apply_width=False,
                        )
                    subscription = NativeScopeSubscription(
                        self, source, request, caps.max_fps
                    )
                else:
                    subscription = await self._subscribe_view(
                        source, request, apply_width
                    )
                source.clients.add(subscription)
                try:
                    await self._notify_demand(source)
                    self._update_renders(request.source_id, source)
                except BaseException:
                    subscription._discard()
                    source.clients.remove(subscription)
                    await _finish(self._notify_demand(source))
                    raise
                if positive and source.unsubscribe is None:
                    self._schedule_retry(request.source_id, source)
                return subscription
            except BaseException:
                if first and source.unsubscribe is not None:
                    try:
                        self._detach(source)
                    finally:
                        await _finish(self._stop(source))
                raise

    async def _start(self, source_id: str, source: _Source) -> None:
        if source.stop_pending:
            await _finish(self._stop(source))
        source.generation += 1
        generation = source.generation
        try:
            source.unsubscribe = source.plugin.on_frame(
                lambda frame: self._receive_frame(source_id, source, generation, frame)
            )
            if source.renderer is not None:

                def receive_render(frame: RenderedFrame) -> None:
                    self._loop.call_soon_threadsafe(
                        self._on_render, source_id, source, generation, frame
                    )

                source.unsubscribe_render = source.renderer.on_render(receive_render)
            await source.plugin.start()
            if source.clients:
                self._update_renders(source_id, source)
        except BaseException:
            try:
                self._detach(source)
            finally:
                await _finish(self._stop(source))
            raise

    def _schedule_retry(self, source_id: str, source: _Source) -> None:
        interval = source.retry_interval
        if interval is None or source.retry_task is not None:
            return

        async def retry() -> None:
            try:
                while True:
                    await asyncio.sleep(interval)
                    async with source.lock:
                        if source.unsubscribe is not None or not any(
                            client._max_fps > 0 for client in source.clients
                        ):
                            return
                        try:
                            await self._start(source_id, source)
                        except Exception:
                            logger.debug(
                                "Scope source %s start failed", source_id, exc_info=True
                            )
                        else:
                            return
            finally:
                if source.retry_task is asyncio.current_task():
                    source.retry_task = None

        source.retry_task = self._loop.create_task(retry())

    async def _subscribe_view(
        self, source: _Source, request: Subscription, apply_width: bool
    ) -> HubSubscription:
        grant = (
            await source.plugin.set_view(
                request.view, request.receiver, apply_width=apply_width
            )
            if request.max_fps > 0
            else GrantedView(
                source.plugin.resolve_view(request.view, request.receiver),
                source.plugin.coverage_for(request.view, request.receiver),
            )
        )
        if (
            not apply_width
            and request.max_fps > 0
            and isinstance(source.plugin, ResumableScopeSource)
        ):
            # Only a context-only web subscription (the requestSeq
            # path) may consume a remembered span resume.
            await source.plugin.resume_view(request.view, request.receiver)
        caps = source.plugin.capabilities()
        native_width = caps.native_width_for(request.receiver)
        return HubSubscription(
            self,
            source,
            request,
            GrantedSubscription(
                request.source_id,
                request.receiver,
                grant.view,
                # MOR-4392 gate round 1: a follow grant carries the
                # truthful native coverage from the start — the same
                # semantics _on_frame publishes on every regrant, so
                # initial and subsequent granted documents agree
                # (the consumer contract accepts native coverage
                # outside the cropped view; the binary frame keeps
                # its in-view intersection). Pinned views keep the
                # in-view crop.
                grant.coverage
                if isinstance(request.view, FollowView)
                else intersect_coverage(grant.view, grant.coverage),
                # Fixed sources cap the grant at the observed native width.
                min(request.width, native_width)
                if caps.resolution == "fixed" and native_width is not None
                else request.width,
                min(request.max_fps, caps.max_fps),
                request.request_seq,
                _request_state(source, request),
            ),
            caps.resolution,
        )

    @staticmethod
    def _detach(source: _Source) -> None:
        source.generation += 1
        source.renders_ready = False
        try:
            if source.unsubscribe is not None:
                unsubscribe, source.unsubscribe = source.unsubscribe, None
                unsubscribe()
        finally:
            if source.unsubscribe_render is not None:
                unsubscribe, source.unsubscribe_render = source.unsubscribe_render, None
                unsubscribe()

    async def _unsubscribe(
        self, client: HubSubscription | NativeScopeSubscription
    ) -> None:
        source = client._source
        async with source.lock:
            if client._closed:
                if (
                    not any(c._max_fps > 0 for c in source.clients)
                    and source.stop_pending
                ):
                    await _finish(self._stop(source))
                return
            client._discard()
            source.clients.remove(client)
            source_id = (
                client._request.source_id
                if isinstance(client, HubSubscription)
                else client._target.source_id
            )
            try:
                self._update_renders(source_id, source)
                await self._notify_demand(source)
            finally:
                if not any(c._max_fps > 0 for c in source.clients):
                    if source.retry_task is not None:
                        task, source.retry_task = source.retry_task, None
                        task.cancel()
                    if source.unsubscribe is not None or source.stop_pending:
                        try:
                            self._detach(source)
                        finally:
                            await _finish(self._stop(source))

    @staticmethod
    async def _notify_demand(source: _Source) -> None:
        if source.on_demand is not None:
            await source.on_demand(
                ScopeDemand(
                    len(source.clients),
                    sum(c._max_fps > 0 for c in source.clients),
                )
            )

    @staticmethod
    async def _stop(source: _Source) -> None:
        source.stop_pending = True
        await source.plugin.stop(release=not source.clients)
        source.stop_pending = False

    @staticmethod
    def _update_renders(source_id: str, source: _Source) -> None:
        if source.renderer is None:
            return
        requests = tuple(
            dict.fromkeys(
                client._render_request
                for client in source.clients
                if isinstance(client, HubSubscription)
                and client._render_request is not None
            )
        )
        try:
            source.renderer.set_renders(requests)
        except Exception as exc:
            logger.warning("Scope source %s set_renders failed: %s", source_id, exc)
            source.renders_ready = False
            for client in source.clients:
                if isinstance(client, HubSubscription) and client._has_rendered:
                    client._clear_render_frames()
        else:
            source.renders_ready = True

    def _on_render(
        self, source_id: str, source: _Source, generation: int, rendered: RenderedFrame
    ) -> None:
        if generation != source.generation or not source.renders_ready:
            return
        request, view, frame = rendered.request, rendered.view, rendered.frame
        clients = [
            client
            for client in source.clients
            if isinstance(client, HubSubscription)
            and client._render_request == request
            and client.granted.receiver == frame.receiver
        ]
        if not clients:
            return
        coverage = rendered.coverage
        seq = source.sequences.get(frame.receiver, 0) + 1
        source.sequences[frame.receiver] = seq
        levels = (
            ScopeLevels(frame.level_max, frame.db_floor, frame.db_per_pixel)
            if frame.level_max is not None and frame.db_per_pixel is not None
            else None
        )
        encoded: dict[bool, bytes] = {}
        for client in clients:
            has_levels = levels is not None and "ext" in client._request.features
            if has_levels not in encoded:
                encoded[has_levels] = self._encoder(
                    ScopeWireFrame(
                        source.plugin.kind,
                        source_id,
                        frame.receiver,
                        view.start_hz,
                        view.end_hz,
                        coverage.start_hz if coverage else view.start_hz,
                        coverage.end_hz if coverage else view.start_hz,
                        request.width,
                        frame.pixels,
                        frame.out_of_range,
                        frame.epoch,
                        seq % (2**32),
                        None,
                        levels=levels if has_levels else None,
                        audio_axis=frame.audio_axis
                        if "ext" in client._request.features
                        else None,
                    )
                )
            grant = client.granted
            state = grant.request_state
            if state == "pending" and source.plugin.view_settled(frame.receiver):
                state = "settled"
            client.granted = replace(
                grant, view=view, coverage=coverage, request_state=state
            )
            delivery = (client.granted, encoded[has_levels])
            if not client._has_rendered:
                client._has_rendered = True
                if client._latest is not None:
                    # Reuse the delivery slot for an unread fallback. If the
                    # client already read it, the render goes through the pacer.
                    client._pending = None
                    client._latest = delivery
                    continue
            client._offer(delivery)

    def _receive_frame(
        self, source_id: str, source: _Source, generation: int, frame: NativeFrame
    ) -> None:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        received_at = self._loop.time()
        if running_loop is self._loop:
            self._on_frame(source_id, source, generation, frame, received_at)
        else:
            self._loop.call_soon_threadsafe(
                self._on_frame, source_id, source, generation, frame, received_at
            )

    def _on_frame(
        self,
        source_id: str,
        source: _Source,
        generation: int,
        frame: NativeFrame,
        received_at: float,
    ) -> None:
        if generation != source.generation or not source.clients:
            return
        now = self._loop.time()
        seq = source.sequences.get(frame.receiver, 0) + 1
        source.sequences[frame.receiver] = seq
        wire_seq = seq % (2**32)
        previous = source.health.get(frame.receiver, ScopeHealth())
        first_pixels_seq = previous.first_pixels_seq
        if first_pixels_seq is None and frame.pixels and not frame.out_of_range:
            first_pixels_seq = wire_seq
        source.health[frame.receiver] = ScopeHealth(
            now,
            now if frame.pixels else previous.last_pixels_at,
            frame.out_of_range,
            frame.coverage,
            first_pixels_seq,
        )
        encoded: dict[tuple[int, View, Coverage | None, bool, bool], bytes] = {}
        native_width = (
            frame.native_width
            if frame.native_width is not None
            else source.plugin.capabilities().native_width_for(frame.receiver)
        )
        renders_changed = False
        capabilities = source.plugin.capabilities()
        audio_zoom = (
            not capabilities.native_fallback
            and source.renderer is not None
            and capabilities.resolution == "view"
        )
        for client in tuple(source.clients):
            if isinstance(client, NativeScopeSubscription):
                if client._target.receiver == frame.receiver:
                    client._offer(ScopeSample(frame, seq, received_at))
                continue
            if client.granted.receiver != frame.receiver:
                continue
            # A zoom analysis frame is rendered from the same spectrum.
            # Wait for that render so a byte-resampled fallback cannot
            # precede it. Legacy audio (edges unknown, fixed resolution)
            # has no render and keeps its canonical frame.
            if audio_zoom and client._max_fps > 0:
                continue
            if not client._view_resolution:
                client.granted = replace(
                    client.granted,
                    width=min(client._request.width, native_width)
                    if native_width is not None
                    else client._request.width,
                )
            if (
                client._render_request is not None
                and client._render_request.width != client.granted.width
            ):
                client._render_request = RenderRequest(
                    client._request.view, client.granted.width
                )
                client._clear_render_frames()
                renders_changed = True
            if client._has_rendered:
                continue
            if client.granted.request_state == "pending" and (
                source.plugin.view_settled(frame.receiver)
            ):
                # MOR-4532: only pending flips, once; the regrant carries it.
                client.granted = replace(client.granted, request_state="settled")
            grant = client.granted
            if isinstance(client._request.view, FollowView):
                # MOR-4392: the follow grant's view is the source's own
                # follow semantics (ScopeSourcePlugin.resolve_follow) —
                # the radio reports the requested window clipped to the
                # live native coverage, an FFT source keeps the requested
                # crop — while the granted coverage stays the truthful
                # native coverage. Following never writes back. Frames
                # without real data keep the resolved view.
                if frame.out_of_range:
                    view = source.plugin.resolve_view(
                        client._request.view, frame.receiver
                    )
                    coverage = intersect_coverage(view, frame.coverage)
                else:
                    view = source.plugin.resolve_follow(
                        client._request.view, frame.coverage, frame.receiver
                    )
                    coverage = frame.coverage
            else:
                view = client._canonical_view
                coverage = intersect_coverage(view, frame.coverage)
            client.granted = replace(grant, view=view, coverage=coverage)
            if grant.max_fps == 0:
                # Passive attach (MOR-4385): the grant tracks the source
                # without set_view writes, but no frames are encoded or
                # delivered.
                continue
            # The wire frame always carries the in-view intersection
            # (ScopeWireFrame requires coverage inside view) while the
            # grant above keeps the truthful native coverage.
            wire_coverage = intersect_coverage(view, frame.coverage)
            has_levels = (
                "ext" in client._request.features
                and frame.level_max is not None
                and frame.db_per_pixel is not None
            )
            # MOR-5865: the frame's own audio axis (TLV 0x02) rides the
            # same feature negotiation as the levels.
            has_axis = frame.audio_axis is not None and (
                "ext" in client._request.features
            )
            key = grant.width, view, wire_coverage, has_levels, has_axis
            if key not in encoded:
                pixels = (
                    max_hold(frame.pixels, frame.coverage, view, grant.width)
                    if frame.pixels is not None and not frame.out_of_range
                    else None
                )
                encoded[key] = self._encoder(
                    ScopeWireFrame(
                        source.plugin.kind,
                        source_id,
                        frame.receiver,
                        view.start_hz,
                        view.end_hz,
                        wire_coverage.start_hz if wire_coverage else view.start_hz,
                        wire_coverage.end_hz if wire_coverage else view.start_hz,
                        grant.width,
                        pixels,
                        frame.out_of_range,
                        frame.epoch,
                        wire_seq,
                        None,
                        # emit when the client decoder lands (S0/frontend PR)
                        None,
                        ScopeLevels(frame.level_max, frame.db_floor, frame.db_per_pixel)
                        if has_levels
                        and frame.level_max is not None
                        and frame.db_per_pixel is not None
                        else None,
                        audio_axis=frame.audio_axis if has_axis else None,
                    )
                )
            client._offer((client.granted, encoded[key]))
        if renders_changed:
            self._update_renders(source_id, source)

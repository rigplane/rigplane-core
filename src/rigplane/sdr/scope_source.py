"""IQ FFT source composed with a backend-neutral IQ provider."""

from __future__ import annotations

import asyncio
import errno
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from typing import Literal
from uuid import uuid4

from rigplane.scope.stats import ScopePipelineStats
from rigplane.scope.hub import _finish
from rigplane.scope.models import (
    Coverage,
    FollowView,
    GrantedView,
    NativeFrame,
    RenderedFrame,
    RenderRequest,
    SourceCapabilities,
    View,
    ViewRequest,
    intersect_coverage,
)
from rigplane.scope.resample import max_hold
from rigplane.sdr.controller import (
    IqTxSink,
    RetuneStatus,
    SdrScopeController,
    max_follow_span_hz,
)
from rigplane.sdr.iq_scope import (
    DEFAULT_DC_BLANK_HZ,
    EngineLine,
    IqFftScope,
    RenderPlan,
    effective_dc_blank_hz,
)
from rigplane.sdr.protocol import (
    IqFailureSource,
    IqResolvedSource,
    IqSource,
    IqSourceStats,
    IqStartupTiming,
)
from rigplane.sdr.stream_hub import IqStationState, IqStreamHub, IqStreamLease
from rigplane.sdr.types import (
    IqBlock,
    IqFailureReason,
    IqRetune,
    IqSourceError,
    IqSourceSpec,
)

FRAME_STALE_S = 2.0
FIRST_START_GRACE_S = 20.0

_DEFAULT_NATIVE_WIDTH = 689
_DEFAULT_FPS = 30
# Starting value pending the S0 Pi-class tick-duration measurement.
_MIN_SPAN_HZ = 1_000


def iq_scope_capabilities(
    *, fps: int = _DEFAULT_FPS, max_span_hz: float | None = None
) -> SourceCapabilities:
    return SourceCapabilities(
        (None,),
        ("center", "free"),
        (),
        None,
        fps,
        "capture center ± usable bandwidth/2",
        resolution="view",
        min_span_hz=min(_MIN_SPAN_HZ, max_span_hz) if max_span_hz else _MIN_SPAN_HZ,
        max_span_hz=max_span_hz,
    )


class IqFftSource:
    kind: Literal["iq_fft"] = "iq_fft"

    def __init__(
        self,
        provider: IqSource | None = None,
        *,
        fft_size: int = 4096,
        native_width: int = _DEFAULT_NATIVE_WIDTH,
        fps: int = _DEFAULT_FPS,
        start_worker: bool = True,
        invert_spectrum: bool = False,
        provider_factory: Callable[[], IqSource] | None = None,
        controller_factory: Callable[[IqTxSink], SdrScopeController] | None = None,
        stream_hub: IqStreamHub | None = None,
        on_placement_status_change: Callable[[], None] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        device_id: str | None = None,
    ) -> None:
        self._stream_hub = stream_hub or IqStreamHub(
            provider,
            provider_factory=provider_factory,
            controller_factory=(
                (lambda _provider, sink: controller_factory(sink))
                if controller_factory is not None
                else None
            ),
        )
        self._device_id = device_id or uuid4().hex
        self._fft_size = fft_size
        self._width = native_width
        self._fps = fps
        self._start_worker = start_worker
        self._invert_spectrum = invert_spectrum
        self._on_placement_status_change = on_placement_status_change
        self._loop = loop
        self._lag_timer: asyncio.TimerHandle | None = None
        self._event_loop_lag_max_s = 0.0
        self._callbacks: list[Callable[[NativeFrame], None]] = []
        self._render_callbacks: list[Callable[[RenderedFrame], None]] = []
        self._requests: tuple[RenderRequest, ...] = ()
        self._active = False
        self._lifecycle = asyncio.Lock()
        self._lease: IqStreamLease | None = None
        self._engine_close_task: asyncio.Task[None] | None = None
        self._started_at: float | None = None
        self.last_live_frame_at: float | None = None
        self._overflow_count = 0
        self._overflow_times: deque[float] = deque()
        self._stats_lock = threading.Lock()
        self._failure_reason: IqFailureReason | None = None
        self._failure_detail: str | None = None
        self._producer = self._make_producer() if self._provider is not None else None

    @property
    def stream_hub(self) -> IqStreamHub:
        return self._stream_hub

    @property
    def _provider(self) -> IqSource | None:
        return self._stream_hub.provider

    @property
    def _controller(self) -> SdrScopeController | None:
        return self._stream_hub.controller if self._active else None

    @property
    def _timer(self) -> asyncio.TimerHandle | None:
        return self._stream_hub._timer if self._active else None

    @property
    def _close_task(self) -> asyncio.Task[None] | None:
        return self._engine_close_task or self._stream_hub.close_task

    @property
    def _close_pending(self) -> bool:
        return self._close_task is not None

    @property
    def device_id(self) -> str:
        return self._device_id

    @property
    def resolved_spec(self) -> IqSourceSpec | None:
        return (
            self._provider.resolved_spec
            if isinstance(self._provider, IqResolvedSource)
            else None
        )

    @property
    def producer(self) -> IqFftScope:
        if self._producer is None:
            self._producer = self._make_producer()
        return self._producer

    def _make_producer(self) -> IqFftScope:
        hub = self._stream_hub

        def dc_blank_hz() -> int:
            provider = hub.provider
            return (
                effective_dc_blank_hz(provider.facts)
                if provider is not None
                else DEFAULT_DC_BLANK_HZ
            )

        return IqFftScope(
            fft_size=self._fft_size,
            fps=self._fps,
            pixel_width=self._width,
            start_worker=self._start_worker,
            invert_spectrum=self._invert_spectrum,
            dc_blank_hz=dc_blank_hz,
        )

    @property
    def active(self) -> bool:
        return self._active

    @property
    def started_at(self) -> float | None:
        return self._started_at

    @property
    def stream_activated_at(self) -> float | None:
        return (
            self._provider.stream_activated_at
            if isinstance(self._provider, IqStartupTiming)
            else self._started_at
        )

    @property
    def start_grace_s(self) -> float:
        measured = (
            self._provider.startup_high_water_s
            if isinstance(self._provider, IqStartupTiming)
            else 0.0
        )
        return max(
            FRAME_STALE_S + measured, FIRST_START_GRACE_S if not measured else 0.0
        )

    def pipeline_stats(self) -> ScopePipelineStats:
        return ScopePipelineStats(
            source=self._provider.source_stats()
            if isinstance(self._provider, IqSourceStats)
            else None,
            engine=self._producer.stats() if self._producer is not None else None,
            event_loop_lag_max_s=self._event_loop_lag_max_s,
        )

    @property
    def overflow_count(self) -> int:
        with self._stats_lock:
            return self._overflow_count

    @property
    def overflow_per_min(self) -> int:
        now = time.monotonic()
        with self._stats_lock:
            while self._overflow_times and self._overflow_times[0] <= now - 60:
                self._overflow_times.popleft()
            return len(self._overflow_times)

    # Compatibility until the web status (PR4) reads failure_reason/failure_detail; removed in PR4.
    @property
    def last_error(self) -> str | None:
        return self.failure_detail

    @property
    def failure_reason(self) -> IqFailureReason | None:
        if self._active and isinstance(self._provider, IqFailureSource):
            return self._provider.failure_reason or self._failure_reason
        return self._failure_reason

    @property
    def failure_detail(self) -> str | None:
        if (
            self._active
            and isinstance(self._provider, IqFailureSource)
            and self._provider.failure_reason is not None
        ):
            return self._provider.failure_detail
        return self._failure_detail

    @property
    def external_retune(self) -> IqRetune | None:
        return (
            self._controller.external_retune if self._controller is not None else None
        )

    @property
    def sample_rate_hz(self) -> int:
        return self._provider.sample_rate_hz if self._provider is not None else 0

    @property
    def tx_frozen(self) -> bool:
        return self._controller is not None and self._controller.tx_frozen

    @property
    def frequency_in_range(self) -> bool:
        return self._controller is None or self._controller.frequency_in_range

    @property
    def retune_status(self) -> RetuneStatus | None:
        return self._controller.retune_status if self._controller is not None else None

    def capabilities(self) -> SourceCapabilities:
        limit = self._max_follow_span(self.sample_rate_hz)
        return iq_scope_capabilities(fps=self._fps, max_span_hz=limit or None)

    def _max_follow_span(self, rate: int) -> float:
        if self._controller is not None:
            return self._controller.max_follow_span(rate)
        if self._stream_hub.controls_placement and self._provider is not None:
            return max_follow_span_hz(rate, self._provider.facts)
        return self._usable_bandwidth(rate) / 2

    def _usable_bandwidth(self, rate: int) -> int:
        provider = self._provider
        usable = provider.facts.usable_bandwidth_hz if provider is not None else None
        return min(usable or rate, rate)

    @staticmethod
    def _capture_coverage(center: int, usable: int) -> Coverage | None:
        if center <= 0 or usable <= 0:
            return None
        half = usable / 2
        return Coverage(max(0, center - half), center + half)

    def _capture_center(self) -> int:
        return self._provider.center_freq_hz if self._provider is not None else 0

    def _follow_target(self, center: int) -> int:
        controller = self._controller
        target = controller.target_frequency_hz if controller is not None else None
        return center if target is None else max(0, target)

    @staticmethod
    def _resolve(
        view: ViewRequest, target: int, limit: float, capture: Coverage | None
    ) -> View:
        if isinstance(view, View):
            return view

        span = min(view.span_hz, limit) if limit else view.span_hz
        if not target:
            return View(0, span)
        half = span / 2

        # Preserve the midpoint even when an offset or a band edge limits
        # how much of the capture fits symmetrically around the VFO.
        if capture is not None and capture.start_hz < target < capture.end_hz:
            half = min(half, target - capture.start_hz, capture.end_hz - target)
        half = min(target, max(half, math.ulp(target)))
        return View(target - half, target + half)

    def resolve_view(self, view: ViewRequest, receiver: int | None = None) -> View:
        return self._grant(view, receiver).view

    def resolve_follow(
        self, view: FollowView, native: Coverage, receiver: int | None = None
    ) -> View:
        if receiver is not None:
            raise ValueError("IQ FFT has no receiver selector")
        center = self._capture_center()
        return self._resolve(
            view,
            self._follow_target(center),
            self._max_follow_span(self.sample_rate_hz),
            native,
        )

    def coverage_for(
        self, view: ViewRequest, receiver: int | None = None
    ) -> Coverage | None:
        if receiver is not None:
            raise ValueError("IQ FFT has no receiver selector")
        return self._capture_coverage(
            self._capture_center(), self._usable_bandwidth(self.sample_rate_hz)
        )

    async def set_view(
        self,
        view: ViewRequest,
        receiver: int | None = None,
        *,
        apply_width: bool = True,
        resume: bool = False,
    ) -> GrantedView:
        return self._grant(view, receiver)

    def _grant(self, view: ViewRequest, receiver: int | None) -> GrantedView:
        if receiver is not None:
            raise ValueError("IQ FFT has no receiver selector")
        center = self._capture_center()
        usable = self._usable_bandwidth(self.sample_rate_hz)
        capture = self._capture_coverage(center, usable)
        resolved = self._resolve(
            view,
            self._follow_target(center),
            self._max_follow_span(self.sample_rate_hz),
            capture,
        )
        return GrantedView(resolved, capture)

    def set_renders(self, requests: tuple[RenderRequest, ...]) -> None:
        """Replace render demand. The next capture tick resolves the absolute plans."""
        if self._lease is not None:
            self._lease.set_fit_span(self._fit_span(requests))
        self._requests = tuple(dict.fromkeys(requests))

    @staticmethod
    def _fit_span(requests: tuple[RenderRequest, ...]) -> float | None:
        return max(
            (r.view.span_hz for r in requests if isinstance(r.view, FollowView)),
            default=None,
        )

    def view_settled(self, receiver: int | None = None) -> bool:
        # No radio write: the view is settled once set_view returns.
        return True

    async def start(self) -> None:
        async with self._lifecycle:
            if self._active:
                return
            if self._lease is not None:
                await self._stop()
            self._active = True
            self._failure_detail = None
            self.last_live_frame_at = None
            with self._stats_lock:
                self._overflow_count = 0
                self._overflow_times.clear()
            try:
                producer = self._producer = self._make_producer()
                if self._loop is None:
                    self._loop = asyncio.get_running_loop()
                self._started_at = self._loop.time()
                self._connect_output(producer, self.device_id)
                self._lease = await self._stream_hub.acquire(
                    lambda block: self._feed(block, producer=producer),
                    tx_sink=self,
                    fit_span_hz=self._fit_span(self._requests),
                    on_status_change=self._on_placement_status_change,
                )
                self._lease.set_fit_span(self._fit_span(self._requests))
                self._event_loop_lag_max_s = 0.0
                self._schedule_lag_probe()
                self._failure_reason = None
            except BaseException as exc:
                try:
                    await self._stop()
                finally:
                    if isinstance(exc, Exception):
                        self._failure_detail = str(exc)
                        self._failure_reason = (
                            exc.reason
                            if isinstance(exc, IqSourceError)
                            else "binding_missing"
                            if isinstance(exc, ImportError)
                            else "device_busy"
                            if isinstance(exc, OSError)
                            and exc.errno in (errno.EADDRINUSE, errno.EBUSY)
                            else "unknown"
                        )
                raise

    async def stop(self, *, release: bool = True) -> None:
        async with self._lifecycle:
            await self._stop()

    async def _stop(self) -> None:
        if (
            not self._active
            and self._lease is None
            and not self._stream_hub.retains_provider
        ):
            return
        close_engine = self._active
        if self._active:
            self._failure_reason = None
            self._failure_detail = None
        self._started_at = None
        self._active = False
        if self._lag_timer is not None:
            self._lag_timer.cancel()
            self._lag_timer = None
        producer = self._producer

        def close_producer() -> None:
            if producer is not None:
                try:
                    producer.on_render(None)
                finally:
                    try:
                        producer.on_canonical(None)
                    finally:
                        producer.close()

        error: BaseException | None = None

        async def finish_close() -> None:
            nonlocal error
            try:
                try:
                    if self._lease is not None:
                        await self._lease.aclose()
                        self._lease = None
                    else:
                        await self._stream_hub.settle()
                finally:
                    if close_engine:
                        await asyncio.to_thread(close_producer)
            except BaseException as exc:
                error = exc

        self._engine_close_task = asyncio.create_task(finish_close())
        try:
            await _finish(self._engine_close_task)
        finally:
            self._engine_close_task = None
        if error is not None:
            raise error

    def replace_provider(self, replacement: IqFftSource) -> None:
        """Apply a replacement during a scope restart."""
        if self._lifecycle.locked() or self._active or self._stream_hub.owns_provider:
            raise RuntimeError("stop IQ acquisition before replacing its provider")
        self._stream_hub = replacement.stream_hub
        self._device_id = replacement.device_id
        self._invert_spectrum = replacement._invert_spectrum
        self._failure_reason = None
        self._failure_detail = None

    def on_radio_state(
        self, freq_hz: int | None, tx_active: bool, rx_until_s: float | None = None
    ) -> None:
        self._stream_hub.update_station(IqStationState(freq_hz, tx_active, rx_until_s))

    def set_tx_active(self, active: bool) -> None:
        self.producer.set_tx_active(active)
        if not active and self.tx_frozen and self._loop is not None:
            self._started_at = self._loop.time()
            self.last_live_frame_at = None

    def _schedule_lag_probe(self) -> None:
        if self._active and self._loop is not None:
            deadline = self._loop.time() + 1.0
            self._lag_timer = self._loop.call_at(deadline, self._measure_lag, deadline)

    def _measure_lag(self, deadline: float) -> None:
        self._lag_timer = None
        if self._active and self._loop is not None:
            self._event_loop_lag_max_s = max(
                self._event_loop_lag_max_s, self._loop.time() - deadline
            )
            self._schedule_lag_probe()

    def on_frame(self, callback: Callable[[NativeFrame], None]) -> Callable[[], None]:
        self._callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

        return unsubscribe

    def on_render(
        self, callback: Callable[[RenderedFrame], None]
    ) -> Callable[[], None]:
        self._render_callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self._render_callbacks:
                self._render_callbacks.remove(callback)

        return unsubscribe

    def _connect_output(self, producer: IqFftScope, device_id: str) -> None:
        capture: Coverage | None = None
        last_geometry = None
        views: dict[RenderRequest, View] = {}

        def coverage_for(center: int, rate: int) -> Coverage | None:
            nonlocal capture, last_geometry, views
            usable = self._usable_bandwidth(rate)
            capture = self._capture_coverage(center, usable)
            target = self._follow_target(center)
            requests = self._requests
            limit = self._max_follow_span(rate)
            geometry = (requests, target, limit, capture)
            if geometry != last_geometry:
                # Resolve against the same block as the FFT, even when a
                # retune is still being applied by the reader.
                views = {
                    r: self._resolve(r.view, target, limit, capture) for r in requests
                }
                producer.set_plans(
                    tuple(
                        RenderPlan(
                            request,
                            intersect_coverage(view, capture) or view,
                            request.width,
                        )
                        for request, view in views.items()
                    )
                )
                last_geometry = geometry
            return capture

        def emit_canonical(line: EngineLine) -> None:
            if not self._active or self._producer is not producer:
                return
            out_of_range = line.out_of_range or not self.frequency_in_range
            self._note_live_line(producer, line)
            frame = self._native(
                line,
                Coverage(line.view.start_hz, line.view.end_hz),
                out_of_range=out_of_range,
                device_id=device_id,
            )
            for callback in tuple(self._callbacks):
                callback(frame)

        def emit_render(plan: RenderPlan, line: EngineLine) -> None:
            if (
                not self._active
                or self._producer is not producer
                or capture is None
                or plan.key not in self._requests
            ):
                return
            view = views[plan.key]
            coverage = intersect_coverage(view, capture)
            follow = isinstance(plan.key.view, FollowView)
            controller = self._controller
            out_of_range = (
                line.out_of_range
                or not self.frequency_in_range
                or coverage is None
                or (
                    follow
                    and (
                        (
                            controller is not None
                            and not controller.follow_window_clear(
                                line.capture_center_hz, view.start_hz, view.end_hz
                            )
                        )
                        or coverage.start_hz != view.start_hz
                        or coverage.end_hz != view.end_hz
                    )
                )
            )
            levels = line.levels
            if (
                levels is not None
                and not out_of_range
                and (
                    line.view.start_hz != view.start_hz
                    or line.view.end_hz != view.end_hz
                )
            ):
                # The engine rendered only the covered interval; the wire
                # contract publishes pixels spanning the whole requested
                # view, with the intersection kept as coverage metadata.
                pixels = max_hold(
                    levels.pixels,
                    Coverage(line.view.start_hz, line.view.end_hz),
                    view,
                    len(levels.pixels),
                )
                line = replace(
                    line,
                    levels=None if pixels is None else replace(levels, pixels=pixels),
                )
            frame = self._native(
                line,
                coverage if coverage is not None and not out_of_range else capture,
                out_of_range=out_of_range,
                device_id=device_id,
                mode="center" if follow else "free",
            )
            if frame.pixels is not None:
                self._note_live_line(producer, line)
            rendered = RenderedFrame(plan.key, view, frame)
            for callback in tuple(self._render_callbacks):
                callback(rendered)

        producer.on_canonical(emit_canonical, coverage_for=coverage_for)
        producer.on_render(emit_render)

    def _note_live_line(self, producer: IqFftScope, line: EngineLine) -> None:
        if not line.out_of_range and line.levels is not None and self._loop is not None:
            self.last_live_frame_at = self._loop.time()
            self._failure_reason = None
            self._failure_detail = None
            controller = self._controller
            if controller is not None and controller.needs_frame(
                line.capture_center_hz
            ):
                self._loop.call_soon_threadsafe(
                    self._acknowledge_frame, producer, controller, line
                )

    def _acknowledge_frame(
        self, producer: IqFftScope, controller: SdrScopeController, line: EngineLine
    ) -> None:
        if self._active and self._producer is producer:
            self._stream_hub.on_frame(
                controller, line.capture_center_hz, line.captured_at_s
            )

    @staticmethod
    def _native(
        line: EngineLine,
        coverage: Coverage,
        *,
        out_of_range: bool,
        device_id: str,
        mode: Literal["center", "free"] = "free",
    ) -> NativeFrame:
        levels = None if out_of_range else line.levels
        return NativeFrame(
            None,
            coverage,
            levels.pixels if levels is not None else None,
            out_of_range,
            native_width=line.native_width,
            mode=mode,
            db_per_pixel=levels.db_per_pixel if levels is not None else None,
            db_floor=levels.db_floor if levels is not None else 0.0,
            level_max=line.level_max,
            device_id=device_id,
        )

    def _feed(self, block: IqBlock, *, producer: IqFftScope | None = None) -> None:
        if not self._active or (
            producer is not None and self._producer is not producer
        ):
            return
        if block.overflow:
            now = time.monotonic()
            with self._stats_lock:
                self._overflow_count += 1
                self._overflow_times.append(now)
                while self._overflow_times and self._overflow_times[0] <= now - 60:
                    self._overflow_times.popleft()
        if block.center_freq_hz != 0:
            (producer or self.producer).feed(block)

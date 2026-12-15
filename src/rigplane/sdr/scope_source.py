"""IQ FFT source composed with a backend-neutral IQ provider."""

from __future__ import annotations

import asyncio
import errno
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Literal
from uuid import uuid4

from rigplane.scope import ScopeFrame
from rigplane.scope.levels import DEFAULT_PIXEL_MAX
from rigplane.scope.stats import ScopePipelineStats
from rigplane.scope.models import (
    Coverage,
    FollowView,
    GrantedView,
    NativeFrame,
    SourceCapabilities,
    View,
    ViewRequest,
)
from rigplane.sdr.controller import SdrScopeController
from rigplane.sdr.iq_scope import IqFftScope
from rigplane.sdr.protocol import (
    IqFailureSource,
    IqResolvedSource,
    IqRetuneSource,
    IqScopeSink,
    IqSource,
    IqSourceStats,
    IqStartGuard,
    IqStartupTiming,
)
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
_DEFAULT_FPS = 20


def iq_scope_capabilities(
    *, native_width: int = _DEFAULT_NATIVE_WIDTH, fps: int = _DEFAULT_FPS
) -> SourceCapabilities:
    return SourceCapabilities(
        (None,), ("free",), (), native_width, fps, "center ± sample_rate/2"
    )


class _CaptureSink:
    """Forward acquisition/TX while the hub owns display-view projection."""

    def __init__(self, producer: IqFftScope) -> None:
        self._producer = producer

    def set_span(self, hz: int | None) -> None:
        """Controller display advice does not crop the shared capture."""

    def set_view_center(self, hz: int) -> None:
        """Each hub subscription projects its own display center."""

    def set_tx_active(self, active: bool) -> None:
        self._producer.set_tx_active(active)

    def feed(self, block: IqBlock) -> None:
        self._producer.feed(block)

    def on_frame(self, callback: Callable[[ScopeFrame], None] | None) -> None:
        self._producer.on_frame(callback)


class IqFftSource:
    kind: Literal["iq_fft"] = "iq_fft"

    def __init__(
        self,
        provider: IqSource | None,
        *,
        fft_size: int = 4096,
        native_width: int = _DEFAULT_NATIVE_WIDTH,
        fps: int = _DEFAULT_FPS,
        start_worker: bool = True,
        invert_spectrum: bool = False,
        provider_factory: Callable[[], IqSource] | None = None,
        controller_factory: Callable[[IqScopeSink], SdrScopeController] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        device_id: str | None = None,
    ) -> None:
        self._provider = provider
        self._device_id = device_id or uuid4().hex
        self._provider_factory = provider_factory
        self._fft_size = fft_size
        self._width = native_width
        self._fps = fps
        self._start_worker = start_worker
        self._invert_spectrum = invert_spectrum
        self._controller_factory = controller_factory
        self._controller: SdrScopeController | None = None
        self._loop = loop
        self._timer: asyncio.TimerHandle | None = None
        self._lag_timer: asyncio.TimerHandle | None = None
        self._event_loop_lag_max_s = 0.0
        self._callbacks: list[Callable[[NativeFrame], None]] = []
        self._active = False
        self._close_pending = False
        self._close_task: asyncio.Task[BaseException | None] | None = None
        self._started_at: float | None = None
        self.last_live_frame_at: float | None = None
        self._overflow_count = 0
        self._overflow_times: deque[float] = deque()
        self._stats_lock = threading.Lock()
        self._failure_reason: IqFailureReason | None = None
        self._failure_detail: str | None = None
        self._producer = self._make_producer() if provider is not None else None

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
        return IqFftScope(
            fft_size=self._fft_size,
            fps=self._fps,
            pixel_width=self._width,
            start_worker=self._start_worker,
            invert_spectrum=self._invert_spectrum,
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

    def capabilities(self) -> SourceCapabilities:
        return iq_scope_capabilities(native_width=self._width, fps=self._fps)

    def resolve_view(self, view: ViewRequest, receiver: int | None = None) -> View:
        if receiver is not None:
            raise ValueError("IQ FFT has no receiver selector")
        if isinstance(view, FollowView):
            center = self._provider.center_freq_hz if self._provider is not None else 0
            if self._controller is not None:
                target = self._controller.target_frequency_hz
                if target is not None:
                    center = target
            start = max(0.0, center - view.span_hz / 2)
            return View(start, start + view.span_hz)
        return view

    def resolve_follow(
        self, view: FollowView, native: Coverage, receiver: int | None = None
    ) -> View:
        """Granted view for a follow request: the requested crop.

        MOR-4385: following never retunes the IQ provider (a partial
        view is a zoom crop), so the grant keeps the requested width
        even when the native passband is wider; the granted coverage
        carries the truthful native coverage (MOR-4392 gate round 1),
        while the binary frame's coverage stays the in-view
        intersection.
        """
        return self.resolve_view(view, receiver)

    def coverage_for(
        self, view: ViewRequest, receiver: int | None = None
    ) -> Coverage | None:
        resolved = self.resolve_view(view, receiver)
        if self._provider is None:
            return None
        center = self._provider.center_freq_hz
        if center <= 0:
            return None
        half = self._provider.sample_rate_hz / 2
        start = max(resolved.start_hz, center - half)
        end = min(resolved.end_hz, center + half)
        return Coverage(start, end) if start < end else None

    async def set_view(
        self,
        view: ViewRequest,
        receiver: int | None = None,
        *,
        apply_width: bool = True,
    ) -> GrantedView:
        # The FFT crop writes nothing, so apply_width changes nothing here.
        resolved = self.resolve_view(view, receiver)
        return GrantedView(resolved, self.coverage_for(resolved, receiver))

    def view_settled(self, receiver: int | None = None) -> bool:
        # No radio write: the view is settled once set_view returns.
        return True

    async def start(self) -> None:
        if self._active:
            return
        if self._close_pending:
            await self.stop()
        self._active = True
        self._failure_detail = None
        self.last_live_frame_at = None
        with self._stats_lock:
            self._overflow_count = 0
            self._overflow_times.clear()
        try:
            provider = self._provider
            if provider is None:
                assert self._provider_factory is not None
                provider = self._provider = self._provider_factory()
            self._producer = self._make_producer()
            if self._loop is None:
                self._loop = asyncio.get_running_loop()
            self._started_at = self._loop.time()
            if self._controller_factory is not None:
                self._controller = self._controller_factory(_CaptureSink(self.producer))
            producer = self.producer
            device_id = self.device_id
            producer.on_frame(
                lambda frame: (
                    self._emit(frame, device_id=device_id)
                    if self._producer is producer
                    else None
                )
            )
            provider.on_block(
                lambda block: (
                    self._feed(block, producer=producer)
                    if self._producer is producer
                    else None
                )
            )
            controller = self._controller
            loop = self._loop
            if controller is not None and isinstance(provider, IqRetuneSource):
                provider.on_retune(
                    lambda event: loop.call_soon_threadsafe(
                        self._external_retuned, controller, event
                    )
                )
            provider.open()
            self._event_loop_lag_max_s = 0.0
            self._schedule_lag_probe()
            self._failure_reason = None
            self._schedule_controller()
        except BaseException as exc:
            try:
                await self.stop()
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
        if self._close_task is not None:
            close_error = await asyncio.shield(self._close_task)
            if close_error is not None:
                raise close_error
            return
        if not self._active and not self._close_pending:
            return
        if self._active:
            self._failure_reason = None
            self._failure_detail = None
        self._started_at = None
        self._active = False
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._lag_timer is not None:
            self._lag_timer.cancel()
            self._lag_timer = None
        self._controller = None
        provider = self._provider
        producer = self._producer
        revocation_error: BaseException | None = None
        try:
            if isinstance(provider, IqStartGuard):
                provider.set_start_allowed_until(None)
        except BaseException as exc:
            revocation_error = exc

        def close() -> None:
            try:
                try:
                    if isinstance(provider, IqRetuneSource):
                        provider.on_retune(None)
                finally:
                    if provider is not None:
                        provider.on_block(None)
            finally:
                try:
                    if provider is not None:
                        provider.close()
                finally:
                    if producer is not None:
                        try:
                            producer.on_frame(None)
                        finally:
                            producer.close()

        self._close_pending = True

        async def finish_close() -> BaseException | None:
            try:
                await asyncio.to_thread(close)
            finally:
                self._close_pending = False
                self._close_task = None
            return revocation_error

        self._close_task = asyncio.create_task(finish_close())
        close_error = await asyncio.shield(self._close_task)
        if close_error is not None:
            raise close_error

    def replace_provider(self, replacement: IqFftSource) -> None:
        """Apply a replacement during a hub-owned restart."""
        if self._active or self._close_pending:
            raise RuntimeError("stop IQ acquisition before replacing its provider")
        self._provider = replacement._provider
        self._device_id = replacement.device_id
        self._provider_factory = replacement._provider_factory
        self._controller_factory = replacement._controller_factory
        self._invert_spectrum = replacement._invert_spectrum
        self._failure_reason = None
        self._failure_detail = None

    def _external_retuned(
        self, controller: SdrScopeController, event: IqRetune
    ) -> None:
        if self._controller is controller:
            controller.on_external_retune(event)
            self._schedule_controller()

    def on_radio_state(
        self, freq_hz: int | None, tx_active: bool, rx_until_s: float | None = None
    ) -> None:
        if self._active and self._controller is not None:
            was_frozen = self.tx_frozen
            self._controller.on_radio_state(freq_hz, tx_active, rx_until_s)
            self._resume_capture_clock(was_frozen)
            self._schedule_controller()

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

    def _schedule_controller(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._active and self._controller is not None and self._loop is not None:
            delay = self._controller.next_action_delay
            if delay is not None:
                # asyncio may fire one clock resolution early. A pending
                # retry must clear that window and advance representable time.
                delay = max(
                    delay,
                    time.get_clock_info("monotonic").resolution,
                    math.ulp(self._loop.time()),
                )
                self._timer = self._loop.call_later(delay, self._tick_controller)

    def _tick_controller(self) -> None:
        self._timer = None
        if self._active and self._controller is not None:
            was_frozen = self.tx_frozen
            self._controller.tick()
            self._resume_capture_clock(was_frozen)
            self._schedule_controller()

    def _resume_capture_clock(self, was_frozen: bool) -> None:
        if was_frozen and not self.tx_frozen and self._loop is not None:
            self._started_at = self._loop.time()
            self.last_live_frame_at = None

    def on_frame(self, callback: Callable[[NativeFrame], None]) -> Callable[[], None]:
        self._callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

        return unsubscribe

    def _feed(self, block: IqBlock, *, producer: IqFftScope | None = None) -> None:
        if not self._active:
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

    def _emit(self, frame: ScopeFrame, *, device_id: str | None = None) -> None:
        if not self._active:
            return
        # A TX freeze before the first live capture has no measured frame
        # geometry yet. Wait for a real frame instead of inventing coverage.
        if frame.start_freq_hz >= frame.end_freq_hz:
            return
        if not self.tx_frozen and self._loop is not None:
            self.last_live_frame_at = self._loop.time()
            self._failure_reason = None
            self._failure_detail = None
        native = NativeFrame(
            None,
            Coverage(frame.start_freq_hz, frame.end_freq_hz),
            frame.pixels or None,
            frame.out_of_range or not self.frequency_in_range,
            mode="free",
            db_per_pixel=frame.db_per_pixel,
            db_floor=frame.db_floor,
            level_max=DEFAULT_PIXEL_MAX,
            device_id=device_id or self.device_id,
        )
        for callback in tuple(self._callbacks):
            callback(native)

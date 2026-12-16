"""Shared acquisition lifecycle for consumers of one IQ source."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from .controller import IqTxSink, RetuneStatus, SdrScopeController
from .protocol import IqRetuneSource, IqSource, IqStartGuard
from .types import IqBlock, IqRetune

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IqStationState:
    freq_hz: int | None
    tx_active: bool
    rx_until_s: float | None = None


IqStationAccess = Callable[[], IqStationState]
ControllerFactory = Callable[[IqSource, IqTxSink], SdrScopeController]


async def _finish_lifecycle(operation: Awaitable[None]) -> None:
    """Keep ownership until a worker has finished, even on cancellation."""
    task = asyncio.ensure_future(operation)
    cancelled = False
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    cancelled = True
        task.result()
    finally:
        if cancelled:
            raise asyncio.CancelledError


class IqStreamLease:
    """One subscription to a stream. Its block callback runs on the reader."""

    def __init__(
        self,
        hub: IqStreamHub,
        on_block: Callable[[IqBlock], None],
        tx_sink: IqTxSink | None,
        fit_span_hz: float | None,
        on_status_change: Callable[[], None] | None,
    ) -> None:
        self._hub = hub
        self._on_block = on_block
        self._tx_sink = tx_sink
        self._fit_span_hz = fit_span_hz
        self._on_status_change = on_status_change

    def set_fit_span(self, hz: float | None) -> None:
        if self in self._hub._leases:
            previous = self._fit_span_hz
            self._fit_span_hz = hz
            try:
                self._hub._apply_fit_span()
            except BaseException:
                self._fit_span_hz = previous
                self._hub._apply_fit_span()
                raise

    async def aclose(self) -> None:
        await self._hub._release(self)


class IqStreamHub:
    """Open the provider for the first lease and close it after the last."""

    def __init__(
        self,
        provider: IqSource | None,
        *,
        provider_factory: Callable[[], IqSource] | None = None,
        controller_factory: ControllerFactory | None = None,
        station_access: IqStationAccess | None = None,
    ) -> None:
        self._provider = provider
        self._provider_factory = provider_factory
        self._controller_factory = controller_factory
        self._station_access = station_access
        self._station: IqStationState | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.controller: SdrScopeController | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._status: tuple[bool, RetuneStatus | None] = (True, None)
        self._tx_frozen = False
        self._lock = asyncio.Lock()
        self._leases: tuple[IqStreamLease, ...] = ()
        self._generation = 0
        self._owned = False
        self._closing_lease: IqStreamLease | None = None
        self.close_task: asyncio.Task[None] | None = None

    @property
    def provider(self) -> IqSource | None:
        return self._provider

    @property
    def controls_placement(self) -> bool:
        return self._controller_factory is not None

    @property
    def owns_provider(self) -> bool:
        return self._owned or self._lock.locked()

    def replace_provider(self, provider: IqSource | None) -> None:
        if self.owns_provider:
            raise RuntimeError("stop IQ acquisition before replacing its provider")
        self._provider = provider

    async def acquire(
        self,
        on_block: Callable[[IqBlock], None],
        *,
        tx_sink: IqTxSink | None = None,
        fit_span_hz: float | None = None,
        on_status_change: Callable[[], None] | None = None,
    ) -> IqStreamLease:
        """Subscribe a nonblocking reader callback."""
        async with self._lock:
            lease = IqStreamLease(
                self, on_block, tx_sink, fit_span_hz, on_status_change
            )
            if self._leases:
                if tx_sink is not None:
                    tx_sink.set_tx_active(self._tx_frozen)
                self._leases += (lease,)
                status = self._status
                try:
                    self._apply_fit_span()
                except BaseException:
                    self._leases = self._leases[:-1]
                    self._apply_fit_span()
                    raise
                if (
                    status == self._status != (True, None)
                    and on_status_change is not None
                ):
                    asyncio.get_running_loop().call_soon(self._notify_status, lease)
                return lease
            if self._owned:
                await self._finish_close()
            provider = self._provider
            if provider is None:
                assert self._provider_factory is not None
                provider = self._provider = self._provider_factory()
            loop = self._loop = asyncio.get_running_loop()
            generation = self._generation
            self._owned = True
            self._leases = (lease,)

            def retuned(event: IqRetune) -> None:
                if generation == self._generation:
                    loop.call_soon_threadsafe(self._external_retuned, generation, event)

            def open_provider() -> None:
                provider.on_block(lambda block: self._deliver(generation, block))
                if self.controller is not None and isinstance(provider, IqRetuneSource):
                    provider.on_retune(retuned)
                provider.open()

            try:
                if self._controller_factory is not None:
                    self.controller = self._controller_factory(provider, self)
                    state = (
                        self._station_access()
                        if self._station_access
                        else self._station
                    )
                    if state is not None:
                        self.update_station(state)
                    self._apply_fit_span()
                await _finish_lifecycle(loop.run_in_executor(None, open_provider))
            except BaseException:
                self._leases = ()
                try:
                    await self._finish_close()
                except BaseException:
                    logger.exception("IQ acquisition rollback failed")
                raise
            return lease

    async def _release(self, lease: IqStreamLease) -> None:
        async with self._lock:
            if lease in self._leases:
                self._leases = tuple(item for item in self._leases if item is not lease)
                if self._leases:
                    self._apply_fit_span()
                else:
                    self._closing_lease = lease
            if self._closing_lease is lease:
                await self._finish_close()

    async def _finish_close(self) -> None:
        self._generation += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self.controller = None
        self._status = (True, None)
        self._tx_frozen = False
        provider = self._provider
        assert provider is not None
        revocation_error: BaseException | None = None
        try:
            if isinstance(provider, IqStartGuard):
                provider.set_start_allowed_until(None)
        except BaseException as exc:
            revocation_error = exc

        task = self.close_task = asyncio.create_task(self._close(provider))
        try:
            await _finish_lifecycle(task)
        finally:
            self.close_task = None
        if revocation_error is not None:
            raise revocation_error

    async def _close(self, provider: IqSource) -> None:
        def close_provider() -> BaseException | None:
            error: BaseException | None = None
            try:
                try:
                    if isinstance(provider, IqRetuneSource):
                        provider.on_retune(None)
                finally:
                    provider.on_block(None)
            except BaseException as exc:
                error = exc
            provider.close()
            return error

        error = await asyncio.to_thread(close_provider)
        self._owned = False
        self._closing_lease = None
        if error is not None:
            raise error

    def update_station(self, state: IqStationState) -> None:
        self._station = state
        if self.controller is not None:
            self.controller.on_radio_state(
                state.freq_hz, state.tx_active, state.rx_until_s
            )
            self._schedule_controller()

    def set_tx_active(self, active: bool) -> None:
        self._tx_frozen = active
        for lease in self._leases:
            if lease._tx_sink is not None:
                try:
                    lease._tx_sink.set_tx_active(active)
                except Exception:
                    logger.exception("IQ consumer failed to apply TX state")

    def _apply_fit_span(self) -> None:
        if self.controller is not None:
            self.controller.set_fit_span(
                max(
                    (
                        lease._fit_span_hz
                        for lease in self._leases
                        if lease._fit_span_hz is not None
                    ),
                    default=None,
                )
            )
            self._schedule_controller()

    def on_frame(
        self, controller: SdrScopeController, center_hz: int, captured_at_s: float
    ) -> None:
        if self.controller is controller:
            controller.on_frame(center_hz, captured_at_s)
            self._schedule_controller()

    def _external_retuned(self, generation: int, event: IqRetune) -> None:
        if generation == self._generation and self.controller is not None:
            self.controller.on_external_retune(event)
            self._schedule_controller()

    def _schedule_controller(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        controller, loop = self.controller, self._loop
        if controller is None or loop is None:
            return
        status = (controller.frequency_in_range, controller.retune_status)
        if status != self._status:
            self._status = status
            for lease in self._leases:
                if lease._on_status_change is not None:
                    loop.call_soon(self._notify_status, lease)
        delay = controller.next_action_delay
        if delay is not None:
            # An early asyncio callback must clear the clock-resolution window.
            delay = max(
                delay,
                time.get_clock_info("monotonic").resolution,
                math.ulp(loop.time()),
            )
            self._timer = loop.call_later(delay, self._tick_controller)

    def _notify_status(self, lease: IqStreamLease) -> None:
        if lease in self._leases and lease._on_status_change is not None:
            lease._on_status_change()

    def _tick_controller(self) -> None:
        self._timer = None
        if self.controller is not None:
            self.controller.tick()
            self._schedule_controller()

    def _deliver(self, generation: int, block: IqBlock) -> None:
        leases = self._leases
        if generation != self._generation or not leases:
            return
        if block.samples.flags.writeable:
            samples = block.samples.view()
            samples.flags.writeable = False
            block = replace(block, samples=samples)
        for lease in leases:
            if generation != self._generation or lease not in self._leases:
                continue
            try:
                lease._on_block(block)
            except Exception:
                logger.exception("IQ consumer failed")

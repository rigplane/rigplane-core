import asyncio
import threading
from collections.abc import Callable

import pytest

from rigplane.scope.models import FollowView, RenderRequest, ScopeTarget
from rigplane.sdr.controller import TX_HOLD_S, IqTxSink, SdrScopeController
from rigplane.sdr.fake import FakeIqSource
from rigplane.sdr.protocol import IqSource
from rigplane.sdr.scope_source import IqFftSource
from rigplane.sdr.stream_hub import IqStationState, IqStreamHub
from rigplane.sdr.types import IqBlock, IqSourceError, IqSourceFacts, SdrConfig
from rigplane.web.server import WebConfig, WebServer


class Provider(FakeIqSource):
    def __init__(self, *, facts: IqSourceFacts | None = None) -> None:
        super().__init__(center_freq_hz=14_100_000, sample_rate_hz=48_000, facts=facts)
        self.opens = self.closes = 0
        self.callbacks: list[Callable[[IqBlock], None]] = []
        self.fail_open = self.fail_close = False

    def on_block(self, callback: Callable[[IqBlock], None] | None) -> None:
        super().on_block(callback)
        if callback is not None:
            self.callbacks.append(callback)

    def open(self) -> None:
        self.opens += 1
        super().open()
        if self.fail_open:
            raise IqSourceError("device_busy")

    def close(self) -> None:
        self.closes += 1
        if self.fail_close:
            raise RuntimeError("device still closing")
        super().close()


async def test_two_leases_share_read_only_blocks_and_fence_closed_generation():
    provider = Provider()
    hub = IqStreamHub(provider)
    first: list[IqBlock] = []
    second: list[IqBlock] = []
    a = await hub.acquire(first.append)
    b = await hub.acquire(second.append)
    provider.pump(1)
    (block,) = first
    assert len(second) == 1 and second[0] is block
    assert not block.samples.flags.writeable
    assert provider.opens == len(provider.callbacks) == 1

    await a.aclose()
    provider.pump(1)
    assert len(first) == 1 and len(second) == 2
    assert provider.closes == 0
    await b.aclose()
    assert provider.closes == 1
    provider.callbacks[0](block)
    assert len(first) == 1 and len(second) == 2

    c = await hub.acquire(first.append)
    provider.callbacks[0](block)
    provider.pump(1)
    assert len(first) == 2 and len(second) == 2
    await c.aclose()


async def test_partial_open_rolls_back_and_can_be_retried():
    provider = Provider()
    provider.fail_open = True
    hub = IqStreamHub(provider)
    with pytest.raises(IqSourceError) as failure:
        await hub.acquire(lambda block: None)
    assert failure.value.reason == "device_busy"
    assert not provider.is_open and provider.closes == 1
    provider.fail_open = False
    lease = await hub.acquire(lambda block: None)
    await lease.aclose()
    assert provider.opens == provider.closes == 2


@pytest.mark.timeout(10)
async def test_cancelled_open_finishes_before_rollback_and_concurrent_acquire(
    virtual_clock,
):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    finish = threading.Event()

    class SlowProvider(Provider):
        def open(self) -> None:
            super().open()
            loop.call_soon_threadsafe(entered.set)
            finish.wait()

    provider = SlowProvider()
    hub = IqStreamHub(provider)
    opening = asyncio.create_task(hub.acquire(lambda block: None))
    await entered.wait()
    opening.cancel()
    next_open = asyncio.create_task(hub.acquire(lambda block: None))
    try:
        await virtual_clock.elapse(0)
        assert not opening.done() and not next_open.done()
        assert provider.opens == 1 and provider.closes == 0
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await opening
    lease = await next_open
    assert provider.opens == 2 and provider.closes == 1
    await lease.aclose()


async def test_failed_close_retains_ownership_until_retry():
    provider = Provider()
    hub = IqStreamHub(provider)
    lease = await hub.acquire(lambda block: None)
    provider.fail_close = True
    with pytest.raises(RuntimeError, match="device still closing"):
        await lease.aclose()
    assert hub.owns_provider
    with pytest.raises(RuntimeError, match="device still closing"):
        await hub.acquire(lambda block: None)
    assert provider.is_open and provider.opens == 1
    provider.fail_close = False
    await lease.aclose()
    assert not hub.owns_provider and provider.closes == 3


async def test_panorama_replacement_waits_for_a_failed_close():
    provider = Provider()
    source = IqFftSource(provider, start_worker=False)
    await source.start()
    provider.fail_close = True
    with pytest.raises(RuntimeError, match="device still closing"):
        await source.stop()
    replacement = IqFftSource(Provider(), start_worker=False)
    assert not source.active
    with pytest.raises(RuntimeError, match="stop IQ acquisition"):
        source.replace_provider(replacement)
    provider.fail_close = False
    await source.stop()
    source.replace_provider(replacement)
    assert source.stream_hub is replacement.stream_hub


async def test_consumer_failure_leaves_peer_streaming():
    provider = Provider()
    hub = IqStreamHub(provider)
    received: list[IqBlock] = []

    def broken(block: IqBlock) -> None:
        raise RuntimeError("consumer failed")

    a = await hub.acquire(broken)
    b = await hub.acquire(received.append)
    provider.pump(1)
    assert len(received) == 1
    await a.aclose()
    provider.pump(1)
    assert len(received) == 2 and provider.closes == 0
    await b.aclose()


@pytest.mark.timeout(10)
@pytest.mark.parametrize("panorama_first", [True, False])
@pytest.mark.parametrize("close_panorama_first", [True, False])
async def test_web_panorama_shares_acquisition_in_both_orders(
    panorama_first,
    close_panorama_first,
    virtual_clock,
):
    provider = Provider()
    server = WebServer(
        None,
        WebConfig(
            radio_model="IC-7610",
            sdr_config=SdrConfig("fake", sample_rate_hz=48_000),
            sdr_source_factory=lambda _config: provider,
        ),
    )
    scope = server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    samples: list[IqBlock] = []
    if panorama_first:
        panorama = await scope.subscribe(ScopeTarget("iq_fft", None))
        receiver = await source.stream_hub.acquire(samples.append)
    else:
        receiver = await source.stream_hub.acquire(samples.append)
        panorama = await scope.subscribe(ScopeTarget("iq_fft", None))
    try:
        provider.pump(1)
        source.producer.process_pending()
        native = await panorama.receive()
        assert native.frame.pixels is not None
        assert source.active and len(samples) == 1
        assert provider.opens == len(provider.callbacks) == 1
        await scope.restart("iq_fft", lambda: None)
        provider.pump(1)
        assert source.active and len(samples) == 2
        assert provider.opens == 1 and provider.closes == 0

        if close_panorama_first:
            await panorama.close()
            provider.pump(1)
            assert not source.active and len(samples) == 3
            assert provider.is_open and provider.closes == 0
        else:
            await receiver.aclose()
            provider.pump(1)
            assert source.active and len(samples) == 2
            assert provider.is_open and provider.closes == 0
    finally:
        await panorama.close()
        await receiver.aclose()
    assert provider.closes == 1 and not provider.is_open


async def test_cached_station_freeze_fit_and_hold_outlive_panorama(virtual_clock):
    class GuardedProvider(Provider):
        permit: float | None = float("inf")
        opened_with: tuple[int, float | None]

        def set_start_allowed_until(self, deadline_s: float | None) -> None:
            self.permit = deadline_s

        def open(self) -> None:
            self.opened_with = (self.center_freq_hz, self.permit)
            super().open()

    class Receiver:
        frozen = False

        def set_tx_active(self, active: bool) -> None:
            self.frozen = active

    def controller_factory(iq: IqSource, sink: IqTxSink) -> SdrScopeController:
        return SdrScopeController(iq, sink, SdrConfig("fake"), clock=virtual_clock)

    provider = GuardedProvider(facts=IqSourceFacts(usable_bandwidth_hz=40_000))
    hub = IqStreamHub(provider, controller_factory=controller_factory)
    panorama = IqFftSource(stream_hub=hub, start_worker=False)
    receiver = Receiver()
    hub.update_station(IqStationState(14_150_000, True))
    lease = await hub.acquire(lambda block: None, tx_sink=receiver, fit_span_hz=2_000)
    try:
        assert provider.opened_with[0] != 14_100_000
        assert provider.opened_with[1] is None and receiver.frozen
        late = Receiver()
        late_lease = await hub.acquire(lambda block: None, tx_sink=late)
        assert late.frozen
        await late_lease.aclose()
        await panorama.start()
        assert panorama.tx_frozen
        panorama.set_renders((RenderRequest(FollowView("vfo", 30_000), 64),))
        controller = hub.controller
        assert controller is not None
        assert controller.span_hz == controller.max_follow_span(48_000) < 20_000

        deadline = virtual_clock() + 1
        hub.update_station(IqStationState(14_150_000, False, deadline))
        await panorama.stop()
        assert controller.span_hz == 2_000
        await virtual_clock.elapse(TX_HOLD_S - 0.001)
        assert receiver.frozen and provider.permit is None
        await virtual_clock.elapse(0.002)
        assert not receiver.frozen and provider.permit == deadline

        hub.update_station(IqStationState(14_150_000, True))
        hub.update_station(IqStationState(14_150_000, False, virtual_clock() + 1))
        assert hub._timer is not None  # the pending TX release
        await lease.aclose()
        assert hub._timer is None
    finally:
        await panorama.stop()
        await lease.aclose()
    assert provider.permit is None and not provider.is_open


@pytest.mark.timeout(10)
async def test_first_open_waits_for_last_close(virtual_clock):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    finish = threading.Event()

    class SlowClose(Provider):
        def close(self) -> None:
            loop.call_soon_threadsafe(entered.set)
            finish.wait()
            super().close()

    provider = SlowClose()
    hub = IqStreamHub(provider)
    lease = await hub.acquire(lambda block: None)
    closing = asyncio.create_task(lease.aclose())
    await entered.wait()
    reopening = asyncio.create_task(hub.acquire(lambda block: None))
    try:
        await virtual_clock.elapse(0)
        assert not closing.done() and not reopening.done()
        assert provider.opens == 1
    finally:
        finish.set()
    await closing
    next_lease = await reopening
    assert provider.opens == 2 and provider.closes == 1
    await next_lease.aclose()

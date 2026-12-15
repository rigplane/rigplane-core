import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from rigplane.sdr import FakeIqSource, scope_source
from rigplane.sdr.controller import SdrScopeController, TX_HOLD_S
from rigplane.sdr.scope_source import IqFftSource
from rigplane.sdr.protocol import IqFailureSource
from rigplane.sdr.types import (
    IqFailureReason,
    IqRetune,
    IqSourceError,
    SdrConfig,
    SoapySourceSpec,
)
from rigplane.scope.models import Coverage, FollowView, View
from rigplane.testing.timing import VirtualClock


class FailingProvider(FakeIqSource):
    failure_reason: IqFailureReason | None = None
    failure_detail: str | None = None


@pytest.mark.parametrize("reason", ["device_busy", "stream_stalled"])
async def test_provider_failure_contract_and_recovery(reason: IqFailureReason):
    provider = FailingProvider(center_freq_hz=10_000_000, sample_rate_hz=48000)
    assert isinstance(provider, IqFailureSource)
    source = IqFftSource(provider, start_worker=False)
    await source.start()
    try:
        provider.failure_reason = reason
        provider.failure_detail = "provider stopped delivering IQ"
        assert source.failure_reason == reason
        assert source.failure_detail == provider.failure_detail
        assert source.last_error == provider.failure_detail
        provider.failure_reason = None
        assert source.failure_detail is None
        assert source.last_error is None
        provider.failure_detail = None
        provider.pump(1)
        source.producer.process_pending()
        assert source.failure_reason is None
        assert source.failure_detail is None
        assert source.last_error is None
    finally:
        await source.stop()


async def test_partial_failure_surface_is_not_a_failure_contract():
    class PartialProvider(FakeIqSource):
        failure_reason = "stream_stalled"

    provider = PartialProvider(center_freq_hz=10_000_000)
    assert not isinstance(provider, IqFailureSource)
    source = IqFftSource(provider, start_worker=False)
    await source.start()
    try:
        assert source.failure_reason is None
        assert source.failure_detail is None
        assert source.last_error is None
    finally:
        await source.stop()


async def test_replacement_clears_failed_open_reason_and_compatibility_error():
    class BusyProvider(FakeIqSource):
        def open(self):
            raise IqSourceError("device_busy")

    source = IqFftSource(BusyProvider(), start_worker=False)
    with pytest.raises(IqSourceError) as failed:
        await source.start()
    assert source.failure_reason == "device_busy"
    assert source.failure_detail == str(failed.value)
    assert source.last_error == str(failed.value)
    await source.stop()
    assert source.failure_reason == "device_busy"
    replacement = IqFftSource(
        FakeIqSource(center_freq_hz=10_000_000),
        device_id="replacement",
        start_worker=False,
    )
    source.replace_provider(replacement)
    assert source.failure_reason is None
    assert source.failure_detail is None
    assert source.last_error is None
    assert source.device_id == "replacement"
    await source.start()
    try:
        assert source.failure_reason is None
        assert source.last_error is None
    finally:
        await source.stop()


async def test_successful_retry_clears_failure_before_first_frame():
    class BusyOnce(FakeIqSource):
        failed = False

        def open(self):
            if not self.failed:
                self.failed = True
                raise IqSourceError("device_busy")
            super().open()

    source = IqFftSource(BusyOnce(), start_worker=False)
    with pytest.raises(IqSourceError):
        await source.start()
    await source.start()
    try:
        assert source.failure_reason is None
        assert source.failure_detail is None
        assert source.last_error is None
        assert source.last_live_frame_at is None
    finally:
        await source.stop()


async def test_lazy_provider_factory_and_resolved_spec_follow_replacement():
    spec = SoapySourceSpec(SdrConfig("driver=fake"))
    provider = FakeIqSource(center_freq_hz=10_000_000, resolved_spec=spec)
    built = []

    def factory():
        built.append(provider)
        return provider

    source = IqFftSource(None, provider_factory=factory, start_worker=False)
    original_id = source.device_id
    assert source.sample_rate_hz == 0 and source.resolved_spec is None
    assert not built and not provider.is_open
    for _ in range(2):
        await source.start()
        try:
            assert source.resolved_spec == spec
            assert source.device_id == original_id
            assert built == [provider]
        finally:
            await source.stop()
    replacement = FakeIqSource(center_freq_hz=10_000_000, sample_rate_hz=48000)
    source.replace_provider(
        IqFftSource(
            None,
            provider_factory=lambda: replacement,
            start_worker=False,
            device_id="lazy-replacement",
        )
    )
    assert source.resolved_spec is None
    await source.start()
    try:
        assert replacement.is_open and not provider.is_open
        assert source.sample_rate_hz == 48000
        assert source.device_id == "lazy-replacement"
    finally:
        await source.stop()


@pytest.mark.timeout(10)
async def test_external_retune_updates_follow_and_old_provider_events_are_ignored(
    virtual_clock,
):
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48000)
    source = controlled_source(provider, virtual_clock)
    await source.start()
    try:
        event = IqRetune(23_000_000, "USB")
        provider.retune_externally(event)
        await virtual_clock.elapse(0)
        assert source.external_retune == event
        assert source.resolve_view(FollowView("vfo", 20000)) == View(
            22_990_000, 23_010_000
        )
        mode_only = replace(event, mode="LSB")
        provider.retune_externally(mode_only)
        await virtual_clock.elapse(0)
        assert source.external_retune == mode_only
        source.on_radio_state(14_100_000, False)
        assert provider.center_freq_hz == 23_000_000
        source.on_radio_state(14_200_000, False)
        await virtual_clock.elapse(0.151)
        assert source.external_retune is None
        assert provider.center_freq_hz == 22_188_000
        delayed = provider._retune_callback
        await source.stop()
        replacement_provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48000)
        source.replace_provider(controlled_source(replacement_provider, virtual_clock))
        await source.start()
        delayed(IqRetune(99_000_000, "AM"))
        await virtual_clock.elapse(0)
        assert source.external_retune is None
        assert replacement_provider.center_freq_hz == 22_088_000
    finally:
        await source.stop()


def controlled_source(
    provider, virtual_clock, *, tx_active=False, invert=False, clock_offset=1_000_000
):
    config = SdrConfig(
        "fake", sample_rate_hz=48000, span_hz=6000, freq_offset_hz=8_000_000
    )

    def controller_factory(sink):
        controller = SdrScopeController(
            provider, sink, config, clock=lambda: virtual_clock() + clock_offset
        )
        controller.on_radio_state(14_100_000, tx_active)
        return controller

    return IqFftSource(
        provider,
        native_width=64,
        start_worker=False,
        controller_factory=controller_factory,
        invert_spectrum=invert,
    )


@pytest.mark.parametrize("invert,peak", [(False, 40), (True, 23)])
async def test_controller_seeds_rf_before_open_without_cropping_capture(
    virtual_clock, invert, peak
):
    class Provider(FakeIqSource):
        def open(self):
            self.opened_at = self.center_freq_hz
            super().open()

    provider = Provider(
        center_freq_hz=0, sample_rate_hz=48000, block_size=4096, tones=[(6000, -6)]
    )
    source = controlled_source(provider, virtual_clock, invert=invert)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        assert source.active
        assert provider.opened_at == 22_088_000
        assert source.resolve_view(FollowView("vfo", 20000)) == View(
            22_090_000, 22_110_000
        )
        provider.pump(1)
        source.producer.process_pending()
        assert frames[-1].coverage == Coverage(22_064_000, 22_112_000)
        assert frames[-1].db_floor < 0
        assert frames[-1].db_per_pixel is not None and frames[-1].db_per_pixel > 0
        assert (
            abs(np.argmax(np.frombuffer(frames[-1].pixels, dtype=np.uint8)) - peak) <= 1
        )
    finally:
        await source.stop()
    assert not source.active and not provider.is_open


async def test_controller_initial_tx_freeze_releases_after_hold(virtual_clock):
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48000)
    source = controlled_source(provider, virtual_clock, tx_active=True)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        provider.pump(1)
        source.producer.process_pending()
        assert source.tx_frozen
        assert not frames  # No measured pre-TX frame exists to freeze yet.
        source.on_radio_state(None, False)
        await virtual_clock.elapse(0.299)
        assert source.tx_frozen
        await virtual_clock.elapse(0.002)
        assert not source.tx_frozen
        provider.pump(1)
        source.producer.process_pending()
        assert not frames[-1].out_of_range and frames[-1].pixels
        assert frames[-1].coverage == Coverage(22_064_000, 22_112_000)
    finally:
        await source.stop()


# asyncio fires a timer up to one clock resolution early
# (BaseEventLoop._run_once moves a handle to ready while its deadline is
# inside time() + _clock_resolution). Production clamps the retry to at
# least the monotonic resolution so a retry scheduled from an early
# callback clears that window instead of spinning. Both sides are pinned
# to a fixed 10 ms here so the early fire is independent of host resolution.
EARLY_FIRE_RESOLUTION_S = 0.01


@pytest.mark.parametrize("clock_offset", [0, 1_000_000])
@pytest.mark.parametrize("start", [0, 5e6])
async def test_early_tx_deadline_callback_waits_without_spinning(
    monkeypatch, clock_offset, start
):
    loop = asyncio.get_running_loop()
    clock_info = SimpleNamespace(resolution=EARLY_FIRE_RESOLUTION_S)
    monkeypatch.setattr(
        scope_source, "time", SimpleNamespace(get_clock_info=lambda _name: clock_info)
    )
    clock = VirtualClock(start=start)
    clock.install(loop)
    try:
        # install() sets its own resolution; uninstall() restores the host's.
        loop._clock_resolution = EARLY_FIRE_RESOLUTION_S  # type: ignore[attr-defined]
        provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48000)
        source = controlled_source(
            provider, clock, tx_active=True, clock_offset=clock_offset
        )
        tick = Mock(wraps=source._tick_controller)
        monkeypatch.setattr(source, "_tick_controller", tick)
        await source.start()
        try:
            source.on_radio_state(None, False)
            # Jump (firing no timers) to 4 ms before the hold ends, then
            # settle so the real loop callback runs: the deadline timer sits
            # inside the 10 ms early-fire window, so it fires exactly once
            # here and must leave a retry pending. No sleep, no looser
            # bound — the margins are unchanged.
            clock.advance(TX_HOLD_S - 0.004)
            await clock.elapse(0)
            tick.assert_called_once_with()
            assert source.tx_frozen
            assert source._timer is not None
            # The retry itself releases the freeze once the hold is over.
            await clock.elapse(0.02)
            assert tick.call_count == 2
            assert not source.tx_frozen
            assert source._timer is None
        finally:
            await source.stop()
    finally:
        clock.uninstall(loop)


async def test_controller_retune_debounce_and_stop_cancel_pending_actions(
    virtual_clock,
):
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48000)
    source = controlled_source(provider, virtual_clock)
    await source.start()
    try:
        source.on_radio_state(14_200_000, False)
        assert provider.center_freq_hz == 22_088_000
        await virtual_clock.elapse(0.1)
        source.on_radio_state(14_300_000, False)
        assert source.resolve_view(FollowView("vfo", 20000)) == View(
            22_290_000, 22_310_000
        )
        await virtual_clock.elapse(0.051)
        assert provider.center_freq_hz == 22_288_000
        source.on_radio_state(14_400_000, True)
        source.on_radio_state(None, False)
        await source.stop()
        await virtual_clock.elapse(1)
        source.on_radio_state(14_500_000, True)
        assert provider.center_freq_hz == 22_288_000
        assert not source.active and not source.tx_frozen
    finally:
        await source.stop()


async def test_controller_outside_provider_range_marks_native_frame(virtual_clock):
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48000)
    source = controlled_source(provider, virtual_clock)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        source.on_radio_state(7_000_000_000, False)
        provider.pump(1)
        source.producer.process_pending()
        assert not source.frequency_in_range
        assert frames[-1].out_of_range
    finally:
        await source.stop()


@pytest.mark.parametrize("failure", ["factory", "open"])
async def test_composition_start_failure_closes_owned_worker(failure):
    class Provider(FakeIqSource):
        def open(self):
            if failure == "open":
                raise RuntimeError("open failed")
            super().open()

    provider = Provider(center_freq_hz=0, sample_rate_hz=48000)

    def factory(sink):
        if failure == "factory":
            raise RuntimeError("factory failed")
        controller = SdrScopeController(provider, sink, SdrConfig("fake"))
        controller.on_radio_state(14_100_000, False)
        return controller

    source = IqFftSource(provider, controller_factory=factory)
    standby = source.producer
    assert standby._thread is None
    try:
        with pytest.raises(RuntimeError, match=f"{failure} failed"):
            await source.start()
        assert not source.active and not provider.is_open
        thread = source.producer._thread
        if failure == "open":
            assert thread is not None
        assert thread is None or not thread.is_alive()
    finally:
        await source.stop()
        source.producer.close()
        standby.close()


async def test_real_iq_provider_full_coverage_peak_and_restart():
    provider = FakeIqSource(
        center_freq_hz=10_000_000,
        sample_rate_hz=48000,
        block_size=4096,
        tones=[(6000, -6)],
        seed=21,
    )
    source = IqFftSource(provider, fft_size=4096, native_width=512, start_worker=False)
    view = View(9_950_000, 10_050_000)
    assert source.coverage_for(view) == Coverage(9_976_000, 10_024_000)
    assert (await source.set_view(view)).coverage == Coverage(9_976_000, 10_024_000)
    frames = []
    source.on_frame(frames.append)
    for _ in range(2):
        await source.start()
        provider.pump(1)
        source.producer.process_pending()
        assert provider.is_open
        frame = frames[-1]
        assert frame.receiver is None
        assert frame.coverage == Coverage(9_976_000, 10_024_000)
        assert abs(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)) - 320) < 5
        await source.stop()
        assert not provider.is_open


async def test_partial_iq_view_zoom_never_retunes_provider():
    provider = FakeIqSource(center_freq_hz=10_000_000, sample_rate_hz=48000)
    source = IqFftSource(provider, start_worker=False)
    view = View(10_012_000, 10_032_000)
    assert (await source.set_view(view)).coverage == Coverage(10_012_000, 10_024_000)
    assert provider.center_freq_hz == 10_000_000


async def test_follow_tracks_provider_retune_through_real_hub():
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import FollowView, Subscription

    provider = FakeIqSource(
        center_freq_hz=10_000_000,
        sample_rate_hz=48000,
        block_size=4096,
        tones=[(6000, -6)],
        seed=21,
    )
    source = IqFftSource(provider, native_width=512, start_worker=False)
    encoded = []

    def encode(frame):
        encoded.append(frame)
        return b"frame"

    hub = ScopeHub(encoder=encode)
    hub.register("iq", source)
    sub = await hub.subscribe(
        Subscription("iq", None, FollowView("vfo", 20000), 512, 20)
    )
    try:
        provider.set_center_freq(11_000_000)
        provider.pump(1)
        source.producer.process_pending()
        assert await sub.receive() == b"frame"
        frame = encoded[-1]
        assert frame.receiver is None
        assert not frame.out_of_range
        assert abs(frame.coverage_start_hz - 10_990_000) < 12
        assert abs(frame.coverage_end_hz - 11_010_000) < 12
        assert frame.pixels is not None
    finally:
        await sub.close()
    assert not provider.is_open


class SampleProvider(FakeIqSource):
    def __init__(self, samples, **kwargs):
        super().__init__(block_size=4096, **kwargs)
        self.samples = samples

    def _generate_samples(self):
        return self.samples


@pytest.mark.parametrize("center,rate", [(11_000_000, 48000), (10_000_000, 96000)])
async def test_new_iq_geometry_discards_old_fft_average(center, rate):
    from rigplane.sdr.types import IqBlock

    noise = (
        np.random.default_rng(22).normal(size=4096)
        + 1j * np.random.default_rng(23).normal(size=4096)
    ).astype(np.complex64) * 0.001
    tone = np.exp(2j * np.pi * 6000 * np.arange(4096) / 48000).astype(np.complex64)
    provider = SampleProvider(tone, center_freq_hz=10_000_000, sample_rate_hz=48000)
    source = IqFftSource(provider, start_worker=False)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    provider.pump(1)
    source.producer.process_pending()
    block = IqBlock(noise, center, rate, 1.0)
    source._feed(block)
    source.producer.process_pending()
    reference_provider = SampleProvider(
        noise, center_freq_hz=center, sample_rate_hz=rate
    )
    reference = IqFftSource(reference_provider, start_worker=False)
    expected = []
    reference.on_frame(expected.append)
    await reference.start()
    reference_provider.pump(1)
    reference.producer.process_pending()
    assert replace(frames[-1], device_id=None) == replace(expected[-1], device_id=None)
    await source.stop()
    await reference.stop()


async def test_replaced_producer_cannot_relabel_its_delayed_frame():
    from rigplane.scope import ScopeFrame

    first = FakeIqSource(center_freq_hz=10_000_000, sample_rate_hz=48000)
    source = IqFftSource(first, start_worker=False, device_id="device-a")
    frames = []
    source.on_frame(frames.append)
    await source.start()
    delayed = source.producer._callback
    first.pump(1)
    source.producer.process_pending()
    assert frames[-1].device_id == "device-a"
    await source.stop()
    second = FakeIqSource(center_freq_hz=10_000_000, sample_rate_hz=48000)
    source.replace_provider(
        IqFftSource(second, start_worker=False, device_id="device-b")
    )
    await source.start()
    try:
        frames.clear()
        delayed(ScopeFrame(0, 0, 9_976_000, 10_024_000, bytes(689), False))
        assert frames == []
        second.pump(1)
        source.producer.process_pending()
        assert frames[-1].device_id == "device-b"
    finally:
        await source.stop()


@pytest.mark.parametrize("narrow_first", [False, True])
@pytest.mark.parametrize("close_narrow", [False, True])
async def test_shared_iq_keeps_full_capture_for_both_views(
    narrow_first, close_narrow, virtual_clock
):
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription

    provider = FakeIqSource(
        center_freq_hz=10_000_000,
        sample_rate_hz=48000,
        block_size=4096,
        tones=[(-12000, -6), (6000, -6)],
        seed=21,
    )
    source = IqFftSource(provider, native_width=1024, start_worker=False)
    encoded = []

    def encode(frame):
        encoded.append(frame)
        return b"frame"

    hub = ScopeHub(encoder=encode)
    hub.register("iq", source)
    views = [View(9_976_000, 10_024_000), View(10_000_000, 10_012_000)]
    order = [1, 0] if narrow_first else [0, 1]
    handles = {}
    for i in order:
        handles[i] = await hub.subscribe(Subscription("iq", None, views[i], 512, 20))
    try:
        for step in range(2):
            await virtual_clock.elapse(0.1)
            encoded.clear()
            provider.pump(1)
            source.producer.process_pending()
            for i, handle in handles.items():
                assert await handle.receive() == b"frame"
                frame = next(f for f in encoded if f.view_start_hz == views[i].start_hz)
                assert frame.coverage_start_hz == views[i].start_hz
                assert frame.coverage_end_hz == views[i].end_hz
                pixels = np.frombuffer(frame.pixels, dtype=np.uint8)
                peaks = [6000] if i == 1 else [-12000, 6000]
                for offset in peaks:
                    index = int(
                        (10_000_000 + offset - views[i].start_hz)
                        * 512
                        / (views[i].end_hz - views[i].start_hz)
                    )
                    assert pixels[max(0, index - 2) : index + 3].max() > 100
            if step == 0:
                await handles.pop(1 if close_narrow else 0).close()
    finally:
        for handle in handles.values():
            await handle.close()
    assert not provider.is_open


async def test_geometry_change_enqueues_on_existing_worker(monkeypatch):
    from unittest.mock import MagicMock

    provider = FakeIqSource(center_freq_hz=10_000_000, sample_rate_hz=48000)
    source = IqFftSource(provider)
    assert source.producer._thread is None
    await source.start()
    provider.pump(1)
    old_producer = source.producer
    old_worker = old_producer._thread
    assert old_worker is not None and old_worker.is_alive()
    close = MagicMock(wraps=old_producer.close)
    monkeypatch.setattr(old_producer, "close", close)
    try:
        provider.set_center_freq(11_000_000)
        provider.pump(1)
        close.assert_not_called()
        assert source.producer is old_producer
        assert old_worker.is_alive()
    finally:
        await source.stop()
        old_producer.close()
    assert not old_worker.is_alive()
    assert not provider.is_open

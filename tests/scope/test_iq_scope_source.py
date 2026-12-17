import asyncio
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from rigplane.sdr import FakeIqSource, stream_hub
from rigplane.sdr.controller import (
    RETUNE_DEBOUNCE_S,
    RETUNE_FRAME_TIMEOUT_S,
    SdrScopeController,
    TX_HOLD_S,
)
from rigplane.sdr.iq_scope import EngineLine
from rigplane.sdr.scope_source import IqFftSource
from rigplane.sdr.protocol import IqFailureSource
from rigplane.sdr.types import (
    IqFailureReason,
    IqRetune,
    IqSourceError,
    IqSourceFacts,
    SdrConfig,
    SoapySourceSpec,
)
from rigplane.scope.models import (
    Coverage,
    FollowView,
    NativeFrame,
    RenderRequest,
    RenderedFrame,
    View,
)
from rigplane.testing.timing import VirtualClock
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import SdrStatusPublic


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
        assert provider.center_freq_hz == 22_195_799
        delayed = provider._retune_callback
        await source.stop()
        replacement_provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48000)
        source.replace_provider(controlled_source(replacement_provider, virtual_clock))
        await source.start()
        delayed(IqRetune(99_000_000, "AM"))
        await virtual_clock.elapse(0)
        assert source.external_retune is None
        assert replacement_provider.center_freq_hz == 22_095_799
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


@pytest.mark.parametrize("invert,peak", [(False, 2560), (True, 1536)])
async def test_controller_seeds_rf_before_open_without_cropping_capture(
    virtual_clock, invert, peak
):
    class Provider(FakeIqSource):
        def open(self):
            self.opened_at = self.center_freq_hz
            super().open()

    provider = Provider(
        center_freq_hz=0, sample_rate_hz=48000, block_size=4096, tones=[(6000, -93)]
    )
    source = controlled_source(provider, virtual_clock, invert=invert)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        assert source.active
        assert provider.opened_at == 22_095_799
        assert source.resolve_view(FollowView("vfo", 6000)) == View(
            22_097_000, 22_103_000
        )
        provider.pump(1)
        source.producer.process_pending()
        assert frames[-1].coverage == Coverage(22_071_799, 22_119_799)
        assert frames[-1].native_width == len(frames[-1].pixels) == 4096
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
        started_at = source.started_at
        assert started_at is not None
        source.last_live_frame_at = started_at
        source.on_radio_state(None, False)
        await virtual_clock.elapse(0.299)
        assert source.tx_frozen and source.started_at == started_at
        await virtual_clock.elapse(0.002)
        assert not source.tx_frozen
        # Frame staleness is measured from the release, not from before TX.
        assert source.started_at is not None and source.started_at > started_at
        assert source.last_live_frame_at is None
        provider.pump(1)
        source.producer.process_pending()
        assert not frames[-1].out_of_range and frames[-1].pixels
        assert frames[-1].coverage == Coverage(22_071_799, 22_119_799)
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
        stream_hub, "time", SimpleNamespace(get_clock_info=lambda _name: clock_info)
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
        tick = Mock(wraps=source.stream_hub._tick_controller)
        monkeypatch.setattr(source.stream_hub, "_tick_controller", tick)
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
            assert source.stream_hub._timer is not None
            # The retry itself releases the freeze once the hold is over.
            await clock.elapse(0.02)
            assert tick.call_count == 2
            assert not source.tx_frozen
            assert source.stream_hub._timer is None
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
        assert provider.center_freq_hz == 22_095_799
        await virtual_clock.elapse(0.1)
        source.on_radio_state(14_300_000, False)
        assert source.resolve_view(FollowView("vfo", 20000)) == View(
            22_290_000, 22_310_000
        )
        await virtual_clock.elapse(0.051)
        assert provider.center_freq_hz == 22_295_799
        source.on_radio_state(14_400_000, True)
        source.on_radio_state(None, False)
        await source.stop()
        await virtual_clock.elapse(1)
        source.on_radio_state(14_500_000, True)
        assert provider.center_freq_hz == 22_295_799
        assert not source.active and not source.tx_frozen
    finally:
        await source.stop()


async def test_controller_outside_provider_range_marks_native_frame(virtual_clock):
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48000)
    source = controlled_source(provider, virtual_clock)
    server = WebServer(None, WebConfig())
    server._iq_scope_source = source
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        source.on_radio_state(7_000_000_000, False)
        provider.pump(1)
        source.producer.process_pending()
        assert not source.frequency_in_range
        assert (
            SdrStatusPublic.model_validate(
                server._sdr_status_payload()
            ).frequencyInRange
            is False
        )
        assert frames[-1].out_of_range
    finally:
        await source.stop()


@pytest.mark.parametrize("stuck", [False, True])
async def test_retuning_status_requires_a_frame_at_the_requested_center(
    virtual_clock, stuck
):
    provider = FakeIqSource(sample_rate_hz=48_000, block_size=4096)
    source = controlled_source(provider, virtual_clock)
    server = WebServer(None, WebConfig())
    server._iq_scope_source = source

    def wire_status():
        return SdrStatusPublic.model_validate(server._sdr_status_payload()).retuneStatus

    await source.start()
    try:
        old_center = provider.center_freq_hz
        await virtual_clock.elapse(1)
        provider.pump(1)
        source.on_radio_state(14_300_000, False)
        assert provider.center_freq_hz == 22_295_799
        assert wire_status() == "retuning"

        # A queued FFT from the old centre cannot acknowledge the retune.
        source.producer.process_pending()
        await virtual_clock.elapse(0)
        assert wire_status() == "retuning"
        assert old_center != provider.center_freq_hz

        if stuck:
            await virtual_clock.elapse(RETUNE_FRAME_TIMEOUT_S + 0.001)
            assert wire_status() == "timeout"
        provider.pump(1)
        source.producer.process_pending()
        await virtual_clock.elapse(0)
        assert wire_status() is None
        assert provider.center_freq_hz == 22_295_799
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
    # Keep the aligned tone below the mapper ceiling for an unambiguous peak.
    provider = FakeIqSource(
        center_freq_hz=10_000_000,
        sample_rate_hz=48000,
        block_size=4096,
        tones=[(6000, -93)],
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
        assert frame.native_width == len(frame.pixels) == 4096
        assert abs(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)) - 2560) <= 1
        await source.stop()
        assert not provider.is_open


async def test_partial_iq_view_zoom_never_retunes_provider():
    provider = FakeIqSource(center_freq_hz=10_000_000, sample_rate_hz=48000)
    source = IqFftSource(provider, start_worker=False)
    view = View(10_012_000, 10_032_000)
    assert (await source.set_view(view)).coverage == Coverage(9_976_000, 10_024_000)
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


@pytest.mark.parametrize(
    "center,rate,epoch",
    [(11_000_000, 48000, 0), (10_000_000, 96000, 0), (10_000_000, 48000, 1)],
)
async def test_new_iq_geometry_discards_old_fft_average(center, rate, epoch):
    from rigplane.sdr.types import IqBlock

    noise = (
        np.random.default_rng(22).normal(size=4096)
        + 1j * np.random.default_rng(23).normal(size=4096)
    ).astype(np.complex64) * 0.001
    if epoch:
        noise = noise[:1024]
    tone = np.exp(2j * np.pi * 6000 * np.arange(4096) / 48000).astype(np.complex64)
    provider = SampleProvider(tone, center_freq_hz=10_000_000, sample_rate_hz=48000)
    source = IqFftSource(provider, start_worker=False)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    provider.pump(1)
    source.producer.process_pending()
    # The previous capture can still be queued when the first new block arrives.
    provider.pump(1)
    block = IqBlock(noise, center, rate, 1.0, source_epoch=epoch)
    assert provider._callback is not None
    provider._callback(block)
    source.producer.process_pending()
    assert source.overflow_count == 0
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
    first = FakeIqSource(center_freq_hz=10_000_000, sample_rate_hz=48000)
    source = IqFftSource(first, start_worker=False, device_id="device-a")
    frames = []
    source.on_frame(frames.append)
    await source.start()
    delayed = source.producer._canonical_callback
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
        delayed(EngineLine(View(9_976_000, 10_024_000), None, 4096, True))
        assert frames == []
        second.pump(1)
        source.producer.process_pending()
        assert frames[-1].device_id == "device-b"
    finally:
        await source.stop()


@pytest.mark.parametrize("narrow_first", [False, True])
@pytest.mark.parametrize("close_narrow", [False, True])
@pytest.mark.timeout(10)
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
            await virtual_clock.elapse(0)
            delivered = {}
            for i, handle in handles.items():
                assert await handle.receive() == b"frame"
                assert handle._has_rendered
                frame = next(
                    f for f in reversed(encoded) if f.view_start_hz == views[i].start_hz
                )
                delivered[i] = frame.pixels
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
                assert delivered[0] != delivered[1]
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


@pytest.mark.parametrize(
    ("rate", "native_width"), [(48_000, 4096), (2_000_000, 16_384)]
)
async def test_source_renders_requested_width_and_rate_selects_canonical_width(
    rate, native_width
):
    provider = FakeIqSource(
        center_freq_hz=10_000_000, sample_rate_hz=rate, block_size=16_384
    )
    source = IqFftSource(provider, start_worker=False)
    native: list[NativeFrame] = []
    rendered: list[RenderedFrame] = []
    source.on_frame(native.append)
    source.on_render(rendered.append)
    request = RenderRequest(FollowView("vfo", rate / 4), 1001)
    await source.start()
    try:
        source.set_renders((request,))
        grant = await source.set_view(request.view)
        provider.pump(1)
        source.producer.process_pending()

        assert len(native) == len(rendered) == 1
        assert isinstance(native[0], NativeFrame)
        assert native[0].native_width == len(native[0].pixels) == native_width
        assert native[0].coverage == grant.coverage == source.coverage_for(request.view)
        assert rendered[0].request == request
        assert rendered[0].view == grant.view
        assert rendered[0].coverage == Coverage(grant.view.start_hz, grant.view.end_hz)
        assert len(rendered[0].frame.pixels) == request.width
    finally:
        await source.stop()


async def test_render_marks_capture_live_on_first_partial_block():
    provider = FakeIqSource(
        center_freq_hz=10_000_000, sample_rate_hz=48_000, block_size=960
    )
    source = IqFftSource(provider, start_worker=False)
    canonical = []
    rendered = []

    def record_canonical(frame: NativeFrame) -> None:
        canonical.append(frame)
        # Canonical now emits on the first partial block too; clear its mark
        # so the assertion below proves emit_render also marks capture live.
        source.last_live_frame_at = None

    source.on_frame(record_canonical)
    source.on_render(rendered.append)
    await source.start()
    try:
        source.set_renders((RenderRequest(FollowView("vfo", 12_000), 64),))
        provider.pump(1)
        source.producer.process_pending()
        assert len(canonical) == 1
        assert len(rendered[-1].frame.pixels) == 64
        assert source.last_live_frame_at is not None
    finally:
        await source.stop()


async def test_slaved_40khz_capture_clamps_follow_to_centered_view(virtual_clock):
    provider = FakeIqSource(
        center_freq_hz=0,
        sample_rate_hz=48_000,
        facts=IqSourceFacts(
            "slaved", center_offset_hz=8_000, usable_bandwidth_hz=40_000
        ),
        block_size=4096,
    )

    def controller_factory(sink):
        controller = SdrScopeController(
            provider, sink, SdrConfig("fake"), virtual_clock
        )
        controller.on_radio_state(7_175_000, False)
        return controller

    source = IqFftSource(
        provider, start_worker=False, controller_factory=controller_factory
    )
    request = RenderRequest(FollowView("vfo", 48_000), 320)
    native = []
    rendered = []
    source.on_frame(native.append)
    source.on_render(rendered.append)
    await source.start()
    try:
        source.set_renders((request,))
        grant = await source.set_view(request.view)
        provider.pump(1)
        source.producer.process_pending()

        assert grant.view == View(7_165_000, 7_185_000)
        assert (
            grant.coverage == source.coverage_for(request.view) == native[-1].coverage
        )
        assert grant.coverage == Coverage(7_163_000, 7_203_000)
        assert native[-1].native_width == 3413
        assert rendered[-1].view == grant.view
        assert rendered[-1].coverage == Coverage(7_165_000, 7_185_000)
        assert len(rendered[-1].frame.pixels) == request.width
    finally:
        await source.stop()


async def test_source_widest_follow_demand_and_debounced_retune_update_plans(
    virtual_clock,
):
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48_000, block_size=4096)
    source = controlled_source(provider, virtual_clock)
    wide = RenderRequest(FollowView("vfo", 20_000), 320)
    narrow = RenderRequest(FollowView("vfo", 2_000), 64)
    absolute = RenderRequest(View(22_080_000, 22_112_000), 320)
    rendered = []
    source.on_render(rendered.append)
    await source.start()
    try:
        source.set_renders((narrow, wide, absolute))
        assert source._controller.span_hz == 20_000
        source.set_renders((narrow, absolute))
        assert source._controller.span_hz == 2_000
        source.on_radio_state(14_200_000, False)
        provider.pump(1)
        source.producer.process_pending()
        assert rendered[-2].view == View(22_199_000, 22_201_000)
        assert rendered[-2].frame.out_of_range and rendered[-2].coverage is None

        await virtual_clock.elapse(RETUNE_DEBOUNCE_S + 0.001)
        provider.pump(1)
        source.producer.process_pending()
        assert rendered[-2].view == View(22_199_000, 22_201_000)
        assert len(rendered[-2].frame.pixels) == narrow.width
        assert rendered[-1].view == absolute.view
        assert rendered[-1].frame.out_of_range

        source.set_renders(())
        assert source._controller.span_hz == 6_000
    finally:
        await source.stop()


async def test_stop_keeps_event_loop_live_during_provider_and_engine_close(monkeypatch):
    loop = asyncio.get_running_loop()
    provider = FakeIqSource()
    source = IqFftSource(provider, start_worker=False)
    await source.start()

    def track_close(close):
        entered = asyncio.Event()
        release = threading.Event()

        def blocking_close():
            loop.call_soon_threadsafe(entered.set)
            try:
                assert release.wait(timeout=5)
            finally:
                close()

        return blocking_close, entered, release

    close_provider, provider_entered, release_provider = track_close(provider.close)
    close_engine, engine_entered, release_engine = track_close(source.producer.close)
    monkeypatch.setattr(provider, "close", close_provider)
    monkeypatch.setattr(source.producer, "close", close_engine)
    stop = asyncio.create_task(source.stop())
    try:
        await asyncio.wait_for(provider_entered.wait(), timeout=2)
        assert not stop.done()
        release_provider.set()
        await asyncio.wait_for(engine_entered.wait(), timeout=2)
        assert not stop.done()
    finally:
        release_provider.set()
        release_engine.set()
        await stop
    assert not provider.is_open

"""Tests for rigplane.sdr.controller — SdrScopeController (MOR-3156)."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import pytest

from rigplane.scope import ScopeFrame
from rigplane.sdr import (
    FakeIqSource,
    IqBlock,
    IqFftScope,
    IqScopeSink,
    IqSource,
    IqSourceFacts,
    SdrConfig,
    UdpIqSourceSpec,
)
from rigplane.sdr.xiegu_udp_source import XieguUdpIqSource
from rigplane.sdr.controller import (
    DEFAULT_SPAN_DIVISOR,
    RETUNE_DEBOUNCE_S,
    RETUNE_FRAME_TIMEOUT_S,
    SdrScopeController,
    TX_HOLD_S,
)

SAMPLE_RATE_HZ = 2_400_000
DEFAULT_OFFSET_HZ = 301_201  # 300 kHz half-span, 1200 Hz DC blank, 1 Hz clearance


class FakeClock:
    """Monotonic clock advanced by hand."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class CountingSource(FakeIqSource):
    """FakeIqSource that records every set_center_freq call."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.retune_calls: list[int] = []

    def set_center_freq(self, hz: int) -> None:
        self.retune_calls.append(int(hz))
        super().set_center_freq(hz)


class LateFactsSource(CountingSource):
    """Publishes measured facts after construction, like the Soapy reader."""

    def publish_facts(self, facts: IqSourceFacts) -> None:
        self._facts = facts


class RecordingSink:
    """IqScopeSink double that records every call in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int | bool | None]] = []
        self.frame_callback: Callable[[ScopeFrame], None] | None = None

    def feed(self, block: IqBlock) -> None:
        self.calls.append(("feed", len(block.samples)))

    def set_tx_active(self, active: bool) -> None:
        self.calls.append(("tx", active))

    def on_frame(self, callback: Callable[[ScopeFrame], None] | None) -> None:
        self.frame_callback = callback

    def of(self, name: str) -> list[int | bool | None]:
        return [value for event, value in self.calls if event == name]


def make_controller(
    *,
    frequency_range: tuple[int, int] = (100_000, 6_000_000_000),
    config: SdrConfig | None = None,
    tx_hold_s: float = TX_HOLD_S,
    sample_rate_hz: int = SAMPLE_RATE_HZ,
    facts: IqSourceFacts | None = None,
) -> tuple[SdrScopeController, CountingSource, RecordingSink, FakeClock]:
    clock = FakeClock()
    source = CountingSource(
        sample_rate_hz=sample_rate_hz,
        frequency_range=frequency_range,
        facts=facts,
    )
    sink = RecordingSink()
    controller = SdrScopeController(
        source,
        sink,
        config if config is not None else SdrConfig(device_args="driver=rtlsdr"),
        clock,
        tx_hold_s=tx_hold_s,
    )
    return controller, source, sink, clock


def make_slaved_controller(
    *,
    config: SdrConfig | None = None,
    facts: IqSourceFacts = IqSourceFacts(
        "slaved", center_offset_hz=8000, usable_bandwidth_hz=40_000
    ),
    frequency_range: tuple[int, int] = (100_000, 6_000_000_000),
) -> tuple[SdrScopeController, CountingSource, RecordingSink, FakeClock]:
    return make_controller(
        config=config,
        sample_rate_hz=48_000,
        facts=facts,
        frequency_range=frequency_range,
    )


def test_real_udp_source_records_controller_computed_centre() -> None:
    source = XieguUdpIqSource(
        UdpIqSourceSpec(
            host="127.0.0.1",
            radio_port=50002,
            receive_port=50001,
            sample_rate_hz=48_000,
            samples_per_datagram=192,
            center_offset_hz=8000,
            usable_bandwidth_hz=40_000,
            tune_min_hz=100_000,
            tune_max_hz=54_000_000,
        )
    )
    sink = RecordingSink()
    controller = SdrScopeController(source, sink, SdrConfig(device_args="driver=fake"))

    controller.on_radio_state(7_175_000, False)

    assert source.is_open is False
    assert source.center_freq_hz == 7_183_000


@pytest.mark.parametrize("center_offset_hz", [8000, -8000])
def test_slaved_default_span_fits_symmetric_view_inside_capture(
    center_offset_hz: int,
) -> None:
    controller, _source, sink, _clock = make_slaved_controller(
        facts=IqSourceFacts(
            "slaved",
            center_offset_hz=center_offset_hz,
            usable_bandwidth_hz=40_000,
        )
    )

    assert controller.span_hz == 24_000


def test_slaved_default_span_uses_sample_rate_without_usable_bandwidth() -> None:
    controller, _source, sink, _clock = make_slaved_controller(
        facts=IqSourceFacts("slaved", center_offset_hz=8000)
    )

    assert controller.span_hz == 32_000


def test_slaved_default_span_clamps_usable_bandwidth_to_sample_rate() -> None:
    controller, _source, sink, _clock = make_slaved_controller(
        facts=IqSourceFacts("slaved", center_offset_hz=8000, usable_bandwidth_hz=96_000)
    )

    assert controller.span_hz == 32_000


def test_slaved_explicit_span_uses_sample_rate_as_capture_limit() -> None:
    with pytest.raises(ValueError, match="span_hz"):
        make_slaved_controller(
            config=SdrConfig(device_args="driver=fake", span_hz=40_000),
            facts=IqSourceFacts(
                "slaved", center_offset_hz=8000, usable_bandwidth_hz=96_000
            ),
        )


def test_slaved_default_span_rejects_offset_outside_usable_window() -> None:
    with pytest.raises(ValueError, match="center_offset_hz.*usable_bandwidth_hz"):
        make_slaved_controller(
            facts=IqSourceFacts(
                "slaved", center_offset_hz=8000, usable_bandwidth_hz=16_000
            )
        )


def test_slaved_rejects_explicit_span_outside_symmetric_capture() -> None:
    with pytest.raises(ValueError, match="span_hz"):
        make_slaved_controller(
            config=SdrConfig(device_args="driver=fake", span_hz=40_000)
        )


def test_slaved_accepts_explicit_span_inside_symmetric_capture() -> None:
    controller, _source, sink, _clock = make_slaved_controller(
        config=SdrConfig(device_args="driver=fake", span_hz=20_000)
    )

    assert controller.span_hz == 20_000


@pytest.mark.parametrize(
    ("center_offset_hz", "tone_offset_hz"),
    [(8000, -8000), (-8000, 8000)],
)
def test_slaved_real_scope_frames_stay_inside_capture(
    center_offset_hz: int, tone_offset_hz: int
) -> None:
    source = FakeIqSource(
        sample_rate_hz=48_000,
        tones=[(tone_offset_hz, -6.0)],
        facts=IqSourceFacts(
            "slaved",
            center_offset_hz=center_offset_hz,
            usable_bandwidth_hz=40_000,
        ),
    )
    scope = IqFftScope(fft_size=4096, start_worker=False)
    frames: list[ScopeFrame] = []
    scope.on_frame(frames.append)
    controller = SdrScopeController(source, scope, SdrConfig(device_args="driver=fake"))
    controller.on_radio_state(7_175_000, False)
    source.on_block(scope.feed)
    source.open()
    try:
        source.pump(1)
        scope.process_pending()
    finally:
        source.close()
        scope.close()

    assert len(frames) == 1
    frame = frames[0]
    capture_low_hz = source.center_freq_hz - source.sample_rate_hz // 2
    capture_high_hz = source.center_freq_hz + source.sample_rate_hz // 2
    assert frame.pixels
    assert frame.out_of_range is False
    assert capture_low_hz <= frame.start_freq_hz <= frame.end_freq_hz <= capture_high_hz


def test_slaved_follows_vfo_immediately_without_debounce_or_duplicate_retune() -> None:
    controller, source, sink, clock = make_slaved_controller()

    controller.on_radio_state(7_175_000, False)

    assert source.center_freq_hz == 7_183_000
    assert source.retune_calls == [7_183_000]

    clock.advance(0.010)
    controller.on_radio_state(7_176_000, False)

    assert source.center_freq_hz == 7_184_000
    assert source.retune_calls == [7_183_000, 7_184_000]
    assert controller.retune_pending is False

    controller.on_radio_state(7_176_000, False)

    assert source.retune_calls == [7_183_000, 7_184_000]


def test_slaved_display_offset_only_changes_view_geometry() -> None:
    controller, source, sink, _clock = make_slaved_controller(
        config=SdrConfig(device_args="driver=fake", freq_offset_hz=1000)
    )
    controller.on_radio_state(7_100_000, False)

    assert source.center_freq_hz == 7_108_000
    assert controller.target_frequency_hz == 7_101_000
    assert controller.span_hz == 26_000


def test_slaved_unknown_frequency_clears_centre_then_recovers() -> None:
    controller, source, _sink, _clock = make_slaved_controller()
    controller.on_radio_state(7_175_000, False)

    controller.on_radio_state(None, False)

    assert source.center_freq_hz == 0
    assert source.retune_calls == [7_183_000, 0]

    controller.on_radio_state(None, False)
    assert source.retune_calls == [7_183_000, 0]

    controller.on_radio_state(7_175_000, False)
    assert source.center_freq_hz == 7_183_000
    assert source.retune_calls == [7_183_000, 0, 7_183_000]


def test_slaved_out_of_range_frequency_clears_centre_then_recovers() -> None:
    controller, source, _sink, _clock = make_slaved_controller(
        frequency_range=(100_000, 30_000_000)
    )
    controller.on_radio_state(7_175_000, False)

    controller.on_radio_state(31_000_000, False)

    assert controller.frequency_in_range is False
    assert source.center_freq_hz == 0
    assert source.retune_calls == [7_183_000, 0]

    controller.on_radio_state(7_175_000, False)
    assert controller.frequency_in_range is True
    assert source.center_freq_hz == 7_183_000


def test_slaved_tx_rising_edge_with_unknown_frequency_still_freezes() -> None:
    controller, source, sink, _clock = make_slaved_controller()
    controller.on_radio_state(7_175_000, False)
    sink.calls.clear()

    controller.on_radio_state(None, True)

    assert sink.calls == [("tx", True)]
    assert source.center_freq_hz == 0


def test_slaved_tx_freeze_uses_same_hold_policy() -> None:
    controller, _source, sink, clock = make_slaved_controller()

    controller.on_radio_state(7_175_000, True)

    assert sink.of("tx") == [True]

    clock.advance(1.0)
    controller.on_radio_state(7_175_000, False)
    sink.calls.clear()
    clock.advance(TX_HOLD_S - 0.001)
    controller.tick()
    assert sink.calls == []

    clock.advance(0.002)
    controller.tick()
    assert sink.calls == [("tx", False)]


def test_default_fit_span_and_sink_contract() -> None:
    controller, source, sink, _clock = make_controller()

    assert isinstance(source, IqSource)
    assert isinstance(sink, IqScopeSink)
    assert not hasattr(IqScopeSink, "set_span")
    assert not hasattr(IqScopeSink, "set_view_center")
    assert controller.span_hz == SAMPLE_RATE_HZ // DEFAULT_SPAN_DIVISOR


def test_configured_span_is_used_without_follow_demand() -> None:
    config = SdrConfig(device_args="driver=rtlsdr", span_hz=300_000)
    controller, _source, sink, _clock = make_controller(config=config)

    assert controller.span_hz == 300_000


@pytest.mark.parametrize(
    ("target_hz", "expect_retune"),
    [
        (14_026_000, False),
        (14_001_000, False),
        (14_358_799, False),
        (14_358_800, True),
        (13_999_999, True),  # The lower view edge touches the DC blank.
        (13_200_000, True),  # The jump crosses the LO into the other lobe.
        (21_000_000, True),
    ],
)
def test_vfo_move_view_shift_vs_retune(target_hz: int, expect_retune: bool) -> None:
    controller, source, sink, clock = make_controller()
    controller.on_radio_state(14_000_000, False)

    assert source.retune_calls == [13_698_799]
    clock.advance(1.0)
    controller.on_radio_state(target_hz, False)

    assert (source.center_freq_hz != 13_698_799) is expect_retune
    if expect_retune:
        assert source.retune_calls == [
            13_698_799,
            target_hz
            + (-DEFAULT_OFFSET_HZ if target_hz > 14_000_000 else DEFAULT_OFFSET_HZ),
        ]
    assert controller.target_frequency_hz == target_hz
    assert controller.retune_pending is False


def test_guard_boundary_and_debounce() -> None:
    controller, source, _, clock = make_controller()
    controller.set_fit_span(600_000)
    controller.on_radio_state(14_000_000, False)
    assert source.retune_calls == [13_698_799]

    clock.advance(0.05)
    controller.on_radio_state(14_358_799, False)
    assert not controller.retune_pending
    controller.on_radio_state(14_358_800, False)
    assert controller.retune_pending
    assert source.retune_calls == [13_698_799]

    clock.advance(0.099)
    controller.tick()
    assert source.retune_calls == [13_698_799]
    clock.advance(0.001)
    controller.tick()
    assert source.retune_calls == [13_698_799, 14_057_599]


def test_measured_headroom_and_lo_side_after_each_500khz_move() -> None:
    controller, source, _, clock = make_controller(
        sample_rate_hz=2_000_000,
        facts=IqSourceFacts(
            usable_bandwidth_hz=1_536_000, dc_correction=True, dc_blank_hz=500
        ),
    )
    controller.set_fit_span(150_000)

    for vfo, direction in [
        (14_000_000, 1),
        (14_500_000, 1),
        (14_000_000, -1),
        (14_500_000, 1),
    ]:
        clock.advance(RETUNE_DEBOUNCE_S + 0.001)
        controller.on_radio_state(vfo, False)
        center = source.retune_calls[-1]
        assert (vfo - center) * direction == 75_501
        assert 768_000 - abs(vfo - center) == 692_499
        assert 768_000 - abs(vfo - center) - 75_000 == 617_499
        assert abs(vfo - center) - 75_000 > 500

    assert len(source.retune_calls) == 4


@pytest.mark.parametrize("wider_span", [160_000, 2_000_000])
def test_zoom_retunes_once_when_wider_window_reaches_dc(wider_span: int) -> None:
    controller, source, _, clock = make_controller(
        sample_rate_hz=2_000_000,
        facts=IqSourceFacts(
            usable_bandwidth_hz=1_536_000, dc_correction=True, dc_blank_hz=500
        ),
    )
    controller.set_fit_span(150_000)
    controller.on_radio_state(14_000_000, False)
    controller.set_fit_span(50_000)
    controller.set_fit_span(150_000)
    assert source.retune_calls == [13_924_499]

    controller.set_fit_span(wider_span)
    assert controller.retune_pending
    clock.advance(RETUNE_DEBOUNCE_S + 0.001)
    controller.tick()
    assert len(source.retune_calls) == 2
    assert controller.span_hz == min(wider_span, 767_498)
    assert 500 < 14_000_000 - source.center_freq_hz - controller.span_hz / 2
    assert 14_000_000 - source.center_freq_hz + controller.span_hz / 2 <= 768_000
    controller.on_radio_state(14_000_000, False)
    assert len(source.retune_calls) == 2


@pytest.mark.parametrize(
    ("correction", "blank", "offset"), [(False, 2_500, 52_501), (None, None, 51_201)]
)
def test_dc_clearance_uses_fact_or_engine_default(correction, blank, offset) -> None:
    controller, source, _, _ = make_controller(
        facts=IqSourceFacts(dc_correction=correction, dc_blank_hz=blank)
    )
    controller.set_fit_span(100_000)
    controller.on_radio_state(14_000_000, False)
    assert source.retune_calls == [14_000_000 - offset]


def test_zoom_out_ignores_guard_until_window_leaves_actual_coverage() -> None:
    controller, source, _, clock = make_controller(
        sample_rate_hz=2_000_000,
        facts=IqSourceFacts(usable_bandwidth_hz=1_536_000, dc_blank_hz=500),
    )
    controller.set_fit_span(100_000)
    controller.on_radio_state(14_000_000, False)
    clock.advance(1)
    controller.on_radio_state(14_510_000, False)
    controller.set_fit_span(150_000)
    assert source.retune_calls == [13_949_499]
    controller.set_fit_span(450_000)
    assert source.retune_calls == [13_949_499, 14_284_499]


def test_fit_span_cap_tracks_facts_published_after_construction() -> None:
    """The provider publishes measured bandwidth after the controller is
    constructed (Soapy measures it while opening the stream); the fit-span
    cap must follow those live facts instead of the construction snapshot."""
    clock = FakeClock()
    source = LateFactsSource(sample_rate_hz=SAMPLE_RATE_HZ)
    controller = SdrScopeController(
        source, RecordingSink(), SdrConfig(device_args="driver=rtlsdr"), clock
    )
    controller.set_fit_span(1_200_000)
    # Before startup there is no measured bandwidth: the sample-rate
    # fallback, minus the 1201 Hz DC clearance placement reserves.
    assert controller.span_hz == 1_198_798

    source.open()
    try:
        source.publish_facts(IqSourceFacts(usable_bandwidth_hz=1_800_000))
        # Half the measured 1.8 MHz band, minus the DC clearance.
        assert controller.span_hz == 898_798

        controller.on_radio_state(14_000_000, False)
        # The LO sits half the capped span plus the DC clearance behind the
        # VFO; the stale 1_198_798 Hz cap would place it at 13_399_400.
        assert source.retune_calls == [13_549_400]

        clock.advance(1.0)
        # Moving toward the LO breaks the DC clearance at this span, so the
        # LO flips behind the travel direction — still at the live-facts
        # offset (the stale cap would target 14_400_600).
        controller.on_radio_state(13_800_000, False)
        assert source.retune_calls == [13_549_400, 14_250_600]
    finally:
        source.close()


def test_zoom_in_cancels_debounced_zoom_out() -> None:
    controller, source, _, clock = make_controller()
    controller.set_fit_span(100_000)
    controller.on_radio_state(14_000_000, False)
    controller.set_fit_span(200_000)
    assert controller.retune_pending
    controller.set_fit_span(50_000)
    clock.advance(1)
    controller.tick()
    assert source.retune_calls == [13_948_799]


def test_band_change_retunes_with_lo_behind_travel() -> None:
    controller, source, sink, clock = make_controller()
    controller.on_radio_state(14_074_000, False)

    clock.advance(1.0)
    controller.on_radio_state(21_225_000, False)

    assert source.retune_calls == [13_772_799, 20_923_799]
    assert source.center_freq_hz == 20_923_799


def test_rapid_dial_spin_debounces_to_one_retune() -> None:
    controller, source, sink, clock = make_controller()
    controller.on_radio_state(14_000_000, False)

    for delay, spin_hz in [
        (0.010, 14_500_000),
        (0.010, 15_000_000),
        (0.010, 15_300_000),
    ]:
        clock.advance(delay)
        controller.on_radio_state(spin_hz, False)

    assert source.retune_calls == [13_698_799]
    assert controller.retune_pending is True

    clock.advance(RETUNE_DEBOUNCE_S - 0.030 - 0.001)
    controller.tick()
    assert source.retune_calls == [13_698_799]

    clock.advance(0.002)
    controller.tick()
    assert source.retune_calls == [13_698_799, 14_998_799]
    assert controller.retune_pending is False


def test_pending_retune_superseded_by_view_shift() -> None:
    controller, source, sink, clock = make_controller()
    controller.on_radio_state(14_000_000, False)

    clock.advance(0.020)
    controller.on_radio_state(14_500_000, False)
    assert controller.retune_pending is True

    clock.advance(0.020)
    controller.on_radio_state(14_030_000, False)
    assert controller.retune_pending is False
    assert source.retune_calls == [13_698_799]

    clock.advance(1.0)
    controller.tick()
    assert source.retune_calls == [13_698_799]


def test_debounced_retune_applies_on_next_radio_state() -> None:
    controller, source, sink, clock = make_controller()
    controller.on_radio_state(14_000_000, False)

    clock.advance(0.020)
    controller.on_radio_state(14_500_000, False)
    assert source.retune_calls == [13_698_799]

    clock.advance(RETUNE_DEBOUNCE_S)
    controller.on_radio_state(14_500_000, False)

    assert source.retune_calls == [13_698_799, 14_198_799]


@pytest.mark.parametrize("out_of_range_hz", [31_000_000, 50_000])
def test_out_of_range_frequency_never_retunes_or_moves_view(
    out_of_range_hz: int,
) -> None:
    controller, source, sink, clock = make_controller(
        frequency_range=(100_000, 30_000_000)
    )
    controller.on_radio_state(14_000_000, False)
    assert controller.frequency_in_range is True

    sink.calls.clear()
    clock.advance(1.0)
    controller.on_radio_state(out_of_range_hz, False)
    assert controller.frequency_in_range is False
    assert source.retune_calls == [13_698_799]
    assert sink.calls == []

    clock.advance(1.0)
    controller.tick()
    assert controller.frequency_in_range is False
    assert source.retune_calls == [13_698_799]
    assert sink.calls == []


def test_frequency_back_in_range_recovers() -> None:
    controller, source, sink, clock = make_controller(
        frequency_range=(100_000, 30_000_000)
    )
    controller.on_radio_state(31_000_000, False)
    assert controller.frequency_in_range is False

    clock.advance(1.0)
    controller.on_radio_state(14_500_000, False)

    assert controller.frequency_in_range is True
    assert source.retune_calls == [14_801_201]


def test_band_edge_retune_clamps_center_to_source_range() -> None:
    controller, source, sink, _clock = make_controller(
        frequency_range=(20_000_000, 20_200_000)
    )
    controller.on_radio_state(20_100_000, False)

    assert source.retune_calls == [20_000_000]
    assert source.center_freq_hz == 20_000_000
    assert controller.frequency_in_range


@pytest.mark.parametrize("edge_hz", [20_000_000, 30_000_000])
def test_tuner_edge_can_use_the_other_side_of_dc(edge_hz: int) -> None:
    controller, source, _, clock = make_controller(
        frequency_range=(20_000_000, 30_000_000),
    )
    if edge_hz > 20_000_000:
        controller.on_radio_state(30_500_000, False)
        clock.advance(1)
    controller.on_radio_state(edge_hz, False)
    center = source.center_freq_hz
    assert 20_000_000 <= center <= 30_000_000
    assert abs(center - edge_hz) == DEFAULT_OFFSET_HZ
    assert controller.frequency_in_range


def test_tx_rising_edge_freezes_immediately() -> None:
    controller, _source, sink, _clock = make_controller()
    controller.on_radio_state(14_000_000, True)

    assert sink.calls == [("tx", True)]


def test_tx_release_holds_then_applies_on_tick() -> None:
    controller, _source, sink, clock = make_controller()
    controller.on_radio_state(14_000_000, True)
    clock.advance(10.0)
    controller.on_radio_state(14_000_000, False)

    sink.calls.clear()
    clock.advance(TX_HOLD_S - 0.001)
    controller.tick()
    assert sink.calls == []

    clock.advance(0.002)
    controller.tick()
    assert sink.calls == [("tx", False)]


def test_tx_release_applies_on_next_radio_state() -> None:
    controller, _source, sink, clock = make_controller()
    controller.on_radio_state(14_000_000, True)
    clock.advance(10.0)
    controller.on_radio_state(14_000_000, False)

    sink.calls.clear()
    clock.advance(TX_HOLD_S + 0.1)
    controller.on_radio_state(14_000_000, False)
    assert sink.calls == [("tx", False)]


def test_tx_rekey_within_hold_never_releases() -> None:
    controller, _source, sink, clock = make_controller()
    controller.on_radio_state(14_000_000, True)
    clock.advance(1.0)
    controller.on_radio_state(14_000_000, False)
    clock.advance(0.100)
    controller.on_radio_state(14_000_000, True)

    clock.advance(0.400)
    controller.tick()
    assert sink.of("tx") == [True]

    clock.advance(0.100)
    controller.on_radio_state(14_000_000, False)
    clock.advance(TX_HOLD_S + 0.001)
    controller.tick()
    assert sink.of("tx") == [True, False]


def test_tx_hold_is_configurable() -> None:
    controller, _source, sink, clock = make_controller(tx_hold_s=1.0)
    controller.on_radio_state(14_000_000, True)
    clock.advance(1.0)
    controller.on_radio_state(14_000_000, False)

    clock.advance(0.999)
    controller.tick()
    assert sink.of("tx") == [True]

    clock.advance(0.002)
    controller.tick()
    assert sink.of("tx") == [True, False]


def test_none_frequency_leaves_tuning_untouched() -> None:
    controller, source, sink, clock = make_controller()
    controller.tick()

    controller.on_radio_state(14_000_000, False)
    sink.calls.clear()

    clock.advance(0.010)
    controller.on_radio_state(None, False)
    controller.tick()

    assert sink.calls == []
    assert source.retune_calls == [13_698_799]
    assert controller.frequency_in_range is True

    controller.on_radio_state(None, True)
    assert sink.of("tx") == [True]


@pytest.mark.parametrize(
    ("offset_hz", "radio_hz", "expected_center_hz", "expected_view_hz"),
    [
        (9_000_000, 14_074_000, 22_772_799, 23_074_000),
        (-8_215_000, 14_074_000, 5_557_799, 5_859_000),
        (0, 14_074_000, 13_772_799, 14_074_000),
    ],
)
def test_if_tap_offset_shifts_sdr_rf_space(
    offset_hz: int, radio_hz: int, expected_center_hz: int, expected_view_hz: int
) -> None:
    config = SdrConfig(device_args="driver=rtlsdr", freq_offset_hz=offset_hz)
    controller, source, sink, _clock = make_controller(config=config)

    controller.on_radio_state(radio_hz, False)

    assert source.retune_calls == [expected_center_hz]
    assert controller.target_frequency_hz == expected_view_hz


def test_controller_source_has_no_threads_or_io() -> None:
    source = (
        Path(__file__)
        .parents[2]
        .joinpath("src", "rigplane", "sdr", "controller.py")
        .read_text()
    )

    for banned in ("threading", "Thread(", "asyncio", "socket", "subprocess"):
        assert banned not in source


def test_pending_action_delay_and_rf_target_use_controller_clock() -> None:
    controller, source, sink, clock = make_controller(
        config=SdrConfig("fake", freq_offset_hz=8_000_000)
    )
    assert controller.target_frequency_hz is None
    assert controller.next_action_delay is None
    controller.on_radio_state(14_000_000, True)
    assert controller.target_frequency_hz == 22_000_000
    assert controller.tx_frozen
    controller.on_radio_state(30_000_000, False)
    assert controller.next_action_delay == pytest.approx(RETUNE_DEBOUNCE_S)
    clock.advance(RETUNE_DEBOUNCE_S)
    controller.tick()
    assert source.center_freq_hz == 38_000_000 - DEFAULT_OFFSET_HZ
    assert controller.next_action_delay == pytest.approx(TX_HOLD_S - RETUNE_DEBOUNCE_S)
    clock.advance(TX_HOLD_S - RETUNE_DEBOUNCE_S)
    controller.tick()
    assert not controller.tx_frozen
    assert controller.retune_status == "retuning"
    assert controller.next_action_delay == pytest.approx(RETUNE_FRAME_TIMEOUT_S)
    clock.advance(RETUNE_FRAME_TIMEOUT_S - 0.001)
    controller.tick()
    assert controller.retune_status == "retuning"
    assert controller.next_action_delay == pytest.approx(0.001)
    clock.advance(0.002)
    controller.tick()
    assert controller.retune_status == "timeout"
    assert controller.next_action_delay is None

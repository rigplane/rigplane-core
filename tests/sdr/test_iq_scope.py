"""Tests for rigplane.sdr.iq_scope — IqFftScope (MOR-3154, MOR-3200)."""

from __future__ import annotations

import asyncio
import math
import sys
import threading
import time
from collections.abc import Callable

import numpy as np
import pytest

from rigplane.scope import ScopeFrame
from rigplane.scope.levels import AdaptiveLevelMapper
from rigplane.scope.models import FollowView, RenderRequest, View
from rigplane.sdr import iq_scope
from rigplane.sdr import FakeIqSource, IqBlock, IqScopeSink
from rigplane.sdr.iq_scope import (
    EngineLine,
    IqFftScope,
    RenderPlan,
    _ZoomChain,
)
from rigplane.scope.stats import EnginePlan


def _plan(center: float, span: float = 2000, width: int = 1000) -> RenderPlan:
    return RenderPlan(
        RenderRequest(FollowView("vfo", span), width),
        View(center - span / 2, center + span / 2),
        width,
    )


def test_render_zoom_resolves_20hz_and_keeps_its_band(
    monkeypatch, virtual_clock
) -> None:
    # the engine reads only `time`; scope_to also patches an `asyncio` name
    monkeypatch.setattr(iq_scope, "asyncio", asyncio, raising=False)
    virtual_clock.scope_to(monkeypatch, iq_scope)
    scope = _make_scope()
    lines: list[EngineLine] = []
    source = _make_source(
        sample_rate_hz=2_000_000,
        tones=[(10_000, -22), (10_020, -22)],
        noise_floor_dbfs=-70,
    )
    builds = []

    def make_chain(*args, **kwargs):
        builds.append(args)
        return _ZoomChain(*args, **kwargs)

    monkeypatch.setattr(iq_scope, "_ZoomChain", make_chain)
    scope.on_render(lambda _, line: lines.append(line))
    plan = _plan(10_010_000)
    scope.set_plans((plan,))
    source.on_block(scope.feed)
    source.open()
    try:
        for _ in range(20):
            source.pump(20)
            scope.process_pending()
        line = lines[-1]
        assert line.view == plan.view
        assert line.levels is not None
        pixels = line.levels.pixels
        left_peak = max(pixels[497:504])
        right_peak = max(pixels[507:514])
        valley = min(pixels[504:507])
        assert (min(left_peak, right_peak) - valley) * line.levels.db_per_pixel >= 10
        assert scope.stats().active_plans == (EnginePlan("zoom", 1024),)

        scope.set_plans((_plan(10_010_001),))
        source.pump(20)
        scope.process_pending()
        assert len(builds) == 1
        assert lines[-1].view.start_hz == 10_009_001

        scope.set_plans((_plan(10_012_000),))
        for _ in range(2):
            source.pump(20)
            scope.process_pending()
        assert len(builds) == 2
    finally:
        source.close()


def test_canonical_native_width_and_direct_plans_share_fft(monkeypatch) -> None:
    scope = _make_scope()
    source = _make_source(sample_rate_hz=2_000_000)
    canonical: list[EngineLine] = []
    legacy: list[ScopeFrame] = []
    lines: list[EngineLine] = []
    scope.on_frame(legacy.append)
    scope.on_canonical(canonical.append)
    scope.on_render(lambda _, line: lines.append(line))
    scope.set_plans((_plan(9_750_000, 125_000, 1000), _plan(10_250_000, 125_000, 1024)))
    fft = np.fft.fft
    sizes = []

    def count_fft(samples, n=None):
        sizes.append(samples.size if n is None else n)
        return fft(samples, n=n)

    monkeypatch.setattr(np.fft, "fft", count_fft)
    _drive(scope, source, legacy, 4)
    assert sizes.count(16_384) == 4  # three partial lines, then one FFT shared by all
    assert sizes.count(4096) == 4
    assert len(legacy[-1].pixels) == 689
    assert len(lines) == 2 and all(line.levels is not None for line in lines)
    assert canonical[-1].native_width == 16_384
    assert canonical[-1].levels is not None
    assert len(canonical[-1].levels.pixels) == 16_384
    assert scope.stats().active_plans == (
        EnginePlan("direct", 4096),
        EnginePlan("canonical", 16_384),
        EnginePlan("direct", 16_384),
        EnginePlan("direct", 16_384),
    )


def test_canonical_first_tick_with_40_ms_iq_blocks(monkeypatch, virtual_clock) -> None:
    monkeypatch.setattr(iq_scope, "asyncio", asyncio, raising=False)
    virtual_clock.scope_to(monkeypatch, iq_scope)
    scope = _make_scope()
    reference = _make_scope()
    rate, block_size, fft_size = 48_000, 1920, 4096
    tone_bin = 256
    source = _make_source(
        sample_rate_hz=rate,
        block_size=block_size,
        tones=[(tone_bin * rate / fft_size, -6)],
    )
    canonical: list[EngineLine] = []
    full_window: list[EngineLine] = []
    rendered: list[tuple[RenderPlan, EngineLine]] = []
    reference_rendered: list[tuple[RenderPlan, EngineLine]] = []
    wide = _plan(source.center_freq_hz, rate, fft_size)
    # Both narrow plans would have used the legacy zoom path. The first is
    # direct in the typed engine, and the second uses its decimator.
    narrow = _plan(source.center_freq_hz, 4000, 200)
    zoom = _plan(source.center_freq_hz, 4000, 4000)
    scope.on_canonical(canonical.append)
    reference.on_canonical(full_window.append)
    scope.on_render(lambda plan, line: rendered.append((plan, line)))
    reference.on_render(lambda plan, line: reference_rendered.append((plan, line)))
    scope.set_plans((wide, narrow, zoom))
    reference.set_plans((wide,))

    spectra = []
    map_with_scale = AdaptiveLevelMapper.map_with_scale

    def record_spectrum(mapper, db):
        # Display pixels can clip a strong tone. Check calibration in dB.
        spectra.append(db.copy())
        return map_with_scale(mapper, db)

    monkeypatch.setattr(AdaptiveLevelMapper, "map_with_scale", record_spectrum)

    def feed(block):
        scope.feed(block)
        reference.feed(block)

    source.on_block(feed)
    source.open()
    try:
        # Normal typed tick cadence (30 Hz), with the first IQ block at 40 ms.
        batches = 0
        for tick in range(1, 7):
            virtual_clock.advance(1 / 30)
            while (batches + 1) * block_size * 30 <= tick * rate:
                source.pump(1)
                batches += 1
            spectra.clear()
            scope.process_pending()
            if tick == 1:
                assert canonical == rendered == []
            if tick == 2:
                assert len(canonical) == 1
                assert [plan for plan, _ in rendered] == [wide]
                first = canonical[0]
                assert first.levels is not None
                assert first.native_width == len(first.levels.pixels) == fft_size
                first_db = spectra[0]
            if tick >= 4:
                if tick == 4:
                    full_db = spectra[0]
                # First step this reference engine only when it has a full
                # FFT, reproducing the previous mapper history.
                reference.process_pending()
                assert canonical[-1] == full_window[-1]
                assert [entry for entry in rendered if entry[0] == wide][-1] == (
                    reference_rendered[-1]
                )
    finally:
        source.close()

    peak = fft_size // 2 + tone_bin
    assert np.argmax(first_db) == np.argmax(full_db) == peak
    assert first_db[peak] == pytest.approx(full_db[peak], abs=0.05)
    # The full-window FFT divides by size and includes Blackman-Harris gain.
    assert full_db[peak] == pytest.approx(-6 + 20 * np.log10(0.35875), abs=0.05)


def test_canonical_counts_only_bins_inside_supplied_coverage() -> None:
    scope = _make_scope()
    source = _make_source(sample_rate_hz=48_000)
    lines: list[EngineLine] = []
    coverage = View(9_980_000, 10_020_000)
    scope.on_canonical(lines.append, coverage_for=lambda _center, _rate: coverage)
    _drive(scope, source, [], 1)
    line = lines[-1]
    assert line.view == coverage and line.levels is not None
    assert len(line.levels.pixels) == line.native_width == 3413


def test_canonical_history_does_not_cross_overflow_or_retune() -> None:
    scope = _make_scope()
    source = _make_source(sample_rate_hz=2_000_000)
    lines: list[EngineLine] = []
    scope.on_canonical(lines.append)
    _drive(scope, source, [], 4)
    assert len(lines) == 4

    source.set_overflow(True)
    _drive(scope, source, [], 1)
    source.set_overflow(False)
    assert scope._raw_samples == 4096
    assert len(lines) == 5
    _drive(scope, source, [], 3)
    assert len(lines) == 8

    source.set_center_freq(11_000_000)
    _drive(scope, source, [], 1)
    assert scope._raw_samples == 4096
    assert len(lines) == 9
    assert lines[-1].view == View(10_000_000, 12_000_000)


def test_render_resolution_floor_and_inverted_zoom(monkeypatch, virtual_clock) -> None:
    # the engine reads only `time`; scope_to also patches an `asyncio` name
    monkeypatch.setattr(iq_scope, "asyncio", asyncio, raising=False)
    virtual_clock.scope_to(monkeypatch, iq_scope)
    scope = _make_scope(invert_spectrum=True)
    source = _make_source(sample_rate_hz=2_000_000, tones=[(10_200, -20)])
    lines: list[EngineLine] = []
    scope.on_render(lambda _, line: lines.append(line))
    plan = _plan(9_990_000, 2000, 4096)
    scope.set_plans((plan,))
    _drive(scope, source, [], 320)
    line = lines[-1]
    # D=500 gives 4000 samples/s, so 2048 would exceed the 0.5 s window.
    assert scope.stats().active_plans == (EnginePlan("zoom", 1024),)
    assert line.levels is not None and len(line.levels.pixels) == plan.width
    pixels = np.frombuffer(line.levels.pixels, dtype=np.uint8)
    assert np.median(np.flatnonzero(pixels == pixels.max())) == pytest.approx(
        1638, abs=10
    )


def test_wide_plan_without_safe_decimator_reports_cpu_limit() -> None:
    scope = _make_scope()
    lines: list[EngineLine] = []
    scope.on_render(lambda _, line: lines.append(line))
    scope.set_plans((_plan(10_000_000, 750_000, 16_384),))
    _drive(scope, _make_source(sample_rate_hz=2_000_000), [], 8)
    assert scope.stats().active_plans == (EnginePlan("direct", 32_768),)
    assert scope.stats().degraded == lines[-1].degraded == "cpu"


def test_render_tx_ticks_report_frozen_and_do_no_fft(monkeypatch) -> None:
    scope = _make_scope()
    lines: list[EngineLine] = []
    source = _make_source(sample_rate_hz=48_000)
    scope.on_canonical(lines.append)
    scope.on_render(lambda _, line: lines.append(line))
    scope.set_plans((_plan(10_000_000, 24_000, 128),))
    _drive(scope, source, [], 1)
    lines.clear()
    scope.set_tx_active(True)

    def unexpected_fft(*_args):
        pytest.fail("FFT ran with TX frozen")

    monkeypatch.setattr(np.fft, "fft", unexpected_fft)
    _drive(scope, source, [], 1)
    assert len(lines) == 2
    assert all(line.out_of_range and line.levels is None for line in lines)
    assert scope.stats().active_plans == ()


def test_render_cpu_backpressure_and_recovery(monkeypatch, virtual_clock) -> None:
    scope = _make_scope()
    # the engine reads only `time`; scope_to also patches an `asyncio` name
    monkeypatch.setattr(iq_scope, "asyncio", asyncio, raising=False)
    virtual_clock.scope_to(monkeypatch, iq_scope)
    source = _make_source(sample_rate_hz=48_000)
    lines: list[EngineLine] = []
    cost_s = 0.1

    def on_render(_plan, line):
        lines.append(line)
        virtual_clock.advance(cost_s)

    scope.on_render(on_render)
    scope.set_plans((_plan(10_001_000, 20_000, 1000),))
    _drive(scope, source, [], 12)
    assert scope.stats().degraded == lines[-1].degraded == "cpu"
    assert scope.stats().active_plans == (EnginePlan("direct", 2048),)
    assert scope.stats().late_ticks == 12
    assert scope.stats().tick_p95_s == pytest.approx(0.1)
    _drive(scope, source, [], 12)
    assert scope._tick_interval == pytest.approx(1 / 15)
    cost_s = 0.005
    for _ in range(150):
        virtual_clock.advance(1 / 15)
        _drive(scope, source, [], 1)
    _drive(scope, source, [], 1)
    assert scope._tick_interval == pytest.approx(1 / 30)
    assert scope.stats().degraded is None and lines[-1].degraded is None
    assert scope.stats().active_plans == (EnginePlan("direct", 4096),)


@pytest.mark.parametrize("typed_output", ["canonical", "render"])
def test_worker_preserves_legacy_cadence_during_typed_throttling(
    monkeypatch, virtual_clock, typed_output
) -> None:
    monkeypatch.setattr(iq_scope, "asyncio", asyncio, raising=False)
    virtual_clock.scope_to(monkeypatch, iq_scope)
    scope = _make_scope(fps=20)
    source = _make_source(sample_rate_hz=48_000)
    origin = virtual_clock.now
    legacy = []
    typed = []

    def record_typed(_line):
        at = virtual_clock.now - origin
        typed.append(at)
        if 1 <= at < 3.5:
            virtual_clock.advance(0.1)

    scope.on_frame(lambda frame: legacy.append((virtual_clock.now - origin, frame)))
    if typed_output == "canonical":
        scope.on_canonical(record_typed)
    else:
        scope.on_render(lambda _, line: record_typed(line))
        scope.set_plans((_plan(10_000_000, 20_000),))

    def wait(delay):
        virtual_clock.advance(delay)
        at = virtual_clock.now - origin
        scope.set_tx_active(at >= 5)
        source.pump(1)
        return at >= 6

    monkeypatch.setattr(scope._stop_event, "wait", wait)
    source.on_block(scope.feed)
    source.open()
    try:
        scope._worker_loop()
    finally:
        source.close()

    def gaps(times, start, stop):
        window = [at for at in times if start < at < stop]
        assert len(window) >= 10
        return np.diff(window)

    legacy_times = [at for at, _ in legacy]
    assert gaps(legacy_times, 0.1, 0.9) == pytest.approx(1 / 20)
    assert gaps(typed, 0.1, 0.9) == pytest.approx(1 / 30)
    assert scope.degraded == "cpu"
    assert gaps(legacy_times, 3.7, 4.9) == pytest.approx(1 / 20)
    assert gaps(typed, 3.7, 4.9) == pytest.approx(1 / 15)
    assert gaps(legacy_times, 5.1, 5.9) == pytest.approx(1 / 20)
    assert all(frame.out_of_range for at, frame in legacy if at >= 5.1)


def test_render_cpu_recovers_with_40_ms_iq_batches(monkeypatch, virtual_clock) -> None:
    monkeypatch.setattr(iq_scope, "asyncio", asyncio, raising=False)
    virtual_clock.scope_to(monkeypatch, iq_scope)
    scope = _make_scope()
    source = _make_source(sample_rate_hz=48_000, block_size=1920)
    lines = []
    cost_s = 0.1

    def on_render(_plan, line):
        lines.append(line)
        virtual_clock.advance(cost_s)

    scope.on_render(on_render)
    scope.set_plans((_plan(10_000_000, 20_000),))
    _drive(scope, source, [], 14)
    assert scope.stats().active_plans == (EnginePlan("direct", 2048),)
    assert scope.degraded == "cpu"
    assert scope._tick_interval == pytest.approx(1 / 30)

    cost_s = 0.005
    origin = virtual_clock.now
    tick_hz = 30
    batch_ms = 40
    batches = 0
    source.open()
    try:
        for tick in range(1, 316):
            virtual_clock.advance(origin + tick / tick_hz - virtual_clock.now)
            if tick * 1000 >= (batches + 1) * batch_ms * tick_hz:
                source.pump(1)
                batches += 1
            scope.process_pending()
            if tick == 300:
                assert scope.degraded == "cpu"
    finally:
        source.close()

    assert batches == 262  # 53 of the 315 render ticks had no input.
    assert scope.degraded is None and lines[-1].degraded is None
    assert scope.stats().active_plans == (EnginePlan("direct", 4096),)


_WORKER_NAME = "IqFftScope-worker"


def _make_source(**kwargs: object) -> FakeIqSource:
    kwargs.setdefault("center_freq_hz", 10_000_000)
    kwargs.setdefault("sample_rate_hz", 2_400_000)
    kwargs.setdefault("block_size", 4096)
    kwargs.setdefault("seed", 21)
    return FakeIqSource(**kwargs)  # type: ignore[arg-type]


def _make_scope(**kwargs: object) -> IqFftScope:
    kwargs.setdefault("fft_size", 4096)
    kwargs.setdefault("start_worker", False)
    return IqFftScope(**kwargs)  # type: ignore[arg-type]


def _drive(
    scope: IqFftScope,
    source: FakeIqSource,
    frames: list[ScopeFrame],
    n_frames: int,
) -> None:
    """Synchronously pump one block and step the sink ``n_frames`` times."""
    source.on_block(scope.feed)
    source.open()
    try:
        for _ in range(n_frames):
            source.pump(1)
            scope.process_pending()
    finally:
        source.close()


def _peak_pixel(frame: ScopeFrame, expected: int, window: int = 4) -> int:
    pixels = np.frombuffer(frame.pixels, dtype=np.uint8)
    lo = max(0, expected - window)
    hi = min(len(pixels), expected + window + 1)
    assert hi > lo, f"empty search window around pixel {expected}"
    return lo + int(np.argmax(pixels[lo:hi]))


def _zoom_ticks(
    scope: IqFftScope,
    source: FakeIqSource,
    frames: list[ScopeFrame],
    n_frames: int,
    blocks_per_tick: int = 30,
) -> None:
    """Pump ``blocks_per_tick`` blocks per worker tick (the 20 fps cadence
    at 2.4 Msps / 4096-sample blocks is ~29 blocks per tick)."""
    source.on_block(scope.feed)
    source.open()
    try:
        for _ in range(100):
            if len(frames) >= n_frames:
                return
            source.pump(blocks_per_tick)
            scope.process_pending()
    finally:
        source.close()
    raise AssertionError(f"only {len(frames)} of {n_frames} zoom frames emitted")


def test_satisfies_iq_scope_sink_protocol() -> None:
    assert isinstance(_make_scope(), IqScopeSink)


def test_module_does_not_import_soapysdr() -> None:
    import rigplane.sdr.iq_scope  # noqa: F401

    assert "SoapySDR" not in sys.modules


def test_full_span_frame_metadata() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    source = _make_source(tones=[(100_000.0, -6.0)])

    _drive(scope, source, frames, 1)
    scope.close()

    assert len(frames) == 1
    frame = frames[0]
    assert frame.receiver == 0
    assert frame.mode == 0
    assert frame.out_of_range is False
    assert frame.start_freq_hz == 10_000_000 - 1_200_000
    assert frame.end_freq_hz == 10_000_000 + 1_200_000
    assert len(frame.pixels) == 689


def test_process_pending_without_data_emits_nothing() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)

    scope.process_pending()

    assert frames == []
    scope.close()


def test_tone_lands_in_expected_pixel() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    source = _make_source(tones=[(100_000.0, -6.0)], noise_floor_dbfs=-95.0)

    _drive(scope, source, frames, 1)
    scope.close()

    pixels = np.frombuffer(frames[0].pixels, dtype=np.uint8)
    # Full 2.4 MHz span: +100 kHz sits at (100k + 1.2M) / 2.4M of the window.
    expected = int((100_000 + 1_200_000) / 2_400_000 * 689)
    peak = _peak_pixel(frames[0], expected)
    assert abs(peak - expected) <= 1
    # Max-hold resampling keeps the narrow (sub-pixel) CW-like signal strong.
    assert int(pixels[peak]) - int(np.median(pixels)) >= 40


def test_two_tones_1khz_apart_resolved_at_48khz_span() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    source = _make_source(
        sample_rate_hz=48_000,
        tones=[(10_000.0, -10.0), (11_000.0, -10.0)],
        noise_floor_dbfs=-95.0,
    )

    _drive(scope, source, frames, 2)
    scope.close()

    pixels = np.frombuffer(frames[-1].pixels, dtype=np.uint8)
    expected_a = int((10_000 + 24_000) / 48_000 * 689)
    expected_b = int((11_000 + 24_000) / 48_000 * 689)
    peak_a = _peak_pixel(frames[-1], expected_a)
    peak_b = _peak_pixel(frames[-1], expected_b)
    assert abs(peak_a - expected_a) <= 2
    assert abs(peak_b - expected_b) <= 2
    valley = int(np.min(pixels[peak_a + 2 : peak_b - 1]))
    assert valley <= min(pixels[peak_a], pixels[peak_b]) - 20


def test_invert_spectrum_mirrors_peak() -> None:
    normal_frames: list[ScopeFrame] = []
    inverted_frames: list[ScopeFrame] = []
    normal = _make_scope()
    normal.on_frame(normal_frames.append)
    inverted = _make_scope(invert_spectrum=True)
    inverted.on_frame(inverted_frames.append)

    _drive(normal, _make_source(tones=[(100_000.0, -6.0)]), normal_frames, 1)
    _drive(inverted, _make_source(tones=[(100_000.0, -6.0)]), inverted_frames, 1)
    normal.close()
    inverted.close()

    expected = int((100_000 + 1_200_000) / 2_400_000 * 689)
    peak_normal = _peak_pixel(normal_frames[0], expected)
    peak_inverted = _peak_pixel(inverted_frames[0], 689 - 1 - expected, window=5)
    assert abs(peak_inverted - (689 - 1 - peak_normal)) <= 1


def test_view_shift_moves_peak() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    source = _make_source(tones=[(100_000.0, -6.0)])
    scope.set_span(600_000)

    _drive(scope, source, frames, 1)
    scope.set_view_center(10_200_000)
    _drive(scope, source, frames, 1)
    scope.close()

    unshifted = int((100_000 + 300_000) / 600_000 * 689)
    shifted = int((100_000 - 200_000 + 300_000) / 600_000 * 689)
    peak_unshifted = _peak_pixel(frames[0], unshifted)
    peak_shifted = _peak_pixel(frames[1], shifted)
    assert abs(peak_unshifted - unshifted) <= 2
    assert abs(peak_shifted - shifted) <= 2
    assert abs((peak_shifted - peak_unshifted) - (shifted - unshifted)) <= 2


def test_view_outside_iq_window_sets_out_of_range() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    source = _make_source(tones=[(100_000.0, -6.0)])

    scope.set_view_center(10_000_000 + 3_000_000)
    _drive(scope, source, frames, 1)
    scope.close()

    assert len(frames) == 1
    assert frames[0].out_of_range is True
    assert frames[0].pixels == b""
    assert frames[0].start_freq_hz == 10_000_000 + 3_000_000 - 1_200_000
    assert frames[0].end_freq_hz == 10_000_000 + 3_000_000 + 1_200_000


def test_set_span_crops_window_and_none_restores_full() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    source = _make_source()
    scope.set_span(600_000)

    _drive(scope, source, frames, 1)
    scope.set_span(None)
    _drive(scope, source, frames, 1)
    scope.close()

    assert frames[0].start_freq_hz == 10_000_000 - 300_000
    assert frames[0].end_freq_hz == 10_000_000 + 300_000
    assert len(frames[0].pixels) == 689
    assert frames[1].start_freq_hz == 10_000_000 - 1_200_000
    assert frames[1].end_freq_hz == 10_000_000 + 1_200_000


def test_tx_freeze_repeats_pixels_and_marks_out_of_range() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    source = _make_source(tones=[(100_000.0, -6.0)])

    _drive(scope, source, frames, 2)
    frozen_pixels = frames[-1].pixels
    scope.set_tx_active(True)
    _drive(scope, source, frames, 2)

    after_source = _make_source(tones=[(-100_000.0, -6.0)])
    scope.set_tx_active(False)
    _drive(scope, after_source, frames, 1)
    scope.close()

    tx_frames = frames[2:4]
    for frame in tx_frames:
        assert frame.out_of_range is True
        assert frame.pixels == frozen_pixels
    assert frames[-1].out_of_range is False
    assert frames[-1].pixels != frozen_pixels


def test_tx_before_any_frame_emits_empty_pixels() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    source = _make_source()

    scope.set_tx_active(True)
    _drive(scope, source, frames, 1)
    scope.close()

    assert len(frames) == 1
    assert frames[0].out_of_range is True
    assert frames[0].pixels == b""


def test_overflow_resets_averaging() -> None:
    frames_a: list[ScopeFrame] = []
    frames_b: list[ScopeFrame] = []
    scope_a = _make_scope()
    scope_a.on_frame(frames_a.append)
    scope_b = _make_scope()
    scope_b.on_frame(frames_b.append)

    noise_a = _make_source(tones=(), noise_floor_dbfs=-95.0, seed=42)
    noise_b = _make_source(tones=(), noise_floor_dbfs=-95.0, seed=42)
    tone_a = _make_source(tones=[(100_000.0, -6.0)], noise_floor_dbfs=-95.0, seed=43)
    tone_b = _make_source(tones=[(100_000.0, -6.0)], noise_floor_dbfs=-95.0, seed=43)
    tone_b.set_overflow(True)

    _drive(scope_a, noise_a, frames_a, 3)
    _drive(scope_a, tone_a, frames_a, 1)
    _drive(scope_b, noise_b, frames_b, 3)
    _drive(scope_b, tone_b, frames_b, 1)
    scope_a.close()
    scope_b.close()

    expected = int((100_000 + 1_200_000) / 2_400_000 * 689)
    peak_a = _peak_pixel(frames_a[-1], expected)
    peak_b = _peak_pixel(frames_b[-1], expected)
    assert frames_b[-1].pixels[peak_b] > frames_a[-1].pixels[peak_a] + 10, (
        "overflow frame must not average with pre-overflow noise"
    )


def test_feed_is_bounded_drop_oldest_and_counts_drops() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    noise = _make_source(tones=(), noise_floor_dbfs=-95.0, seed=5)
    tone = _make_source(tones=[(100_000.0, -6.0)], noise_floor_dbfs=-95.0, seed=6)
    noise.on_block(scope.feed)
    noise.open()
    noise.pump(70)
    assert scope.dropped_blocks == 6
    noise.close()

    tone.on_block(scope.feed)
    tone.open()
    tone.pump(1)
    tone.close()

    scope.process_pending()
    scope.close()

    assert len(frames) == 1
    expected = int((100_000 + 1_200_000) / 2_400_000 * 689)
    peak = _peak_pixel(frames[0], expected)
    assert abs(peak - expected) <= 1


def test_short_block_is_padded_and_still_frames() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)

    scope.feed(
        IqBlock(
            samples=np.zeros(1024, dtype=np.complex64),
            center_freq_hz=10_000_000,
            sample_rate_hz=2_400_000,
            timestamp_s=0.0,
        )
    )
    scope.process_pending()
    scope.close()

    assert len(frames) == 1
    assert len(frames[0].pixels) == 689


def test_frames_are_deterministic_for_equal_input() -> None:
    frames_a: list[ScopeFrame] = []
    frames_b: list[ScopeFrame] = []
    scope_a = _make_scope()
    scope_a.on_frame(frames_a.append)
    scope_b = _make_scope()
    scope_b.on_frame(frames_b.append)

    _drive(scope_a, _make_source(tones=[(100_000.0, -6.0)], seed=7), frames_a, 3)
    _drive(scope_b, _make_source(tones=[(100_000.0, -6.0)], seed=7), frames_b, 3)
    scope_a.close()
    scope_b.close()

    assert [f.pixels for f in frames_a] == [f.pixels for f in frames_b]


def test_close_joins_worker_and_is_idempotent() -> None:
    frames: list[ScopeFrame] = []
    scope = IqFftScope(fft_size=4096)  # worker enabled
    scope.on_frame(frames.append)
    scope.feed(
        IqBlock(
            samples=np.zeros(4096, dtype=np.complex64),
            center_freq_hz=10_000_000,
            sample_rate_hz=2_400_000,
            timestamp_s=0.0,
        )
    )
    scope.close()
    scope.close()

    workers = [t for t in threading.enumerate() if t.name == _WORKER_NAME]
    assert workers == []
    scope.feed(
        IqBlock(
            samples=np.zeros(4096, dtype=np.complex64),
            center_freq_hz=10_000_000,
            sample_rate_hz=2_400_000,
            timestamp_s=2.0,
        )
    )  # feeding a closed sink must not raise


def test_worker_thread_emits_frames_from_background_source() -> None:
    frames: list[ScopeFrame] = []
    got_frame = threading.Event()
    lock = threading.Lock()

    def collector(frame: ScopeFrame) -> None:
        with lock:
            frames.append(frame)
        got_frame.set()

    scope = IqFftScope(fft_size=4096)  # worker enabled
    scope.on_frame(collector)
    source = _make_source(
        tones=[(100_000.0, -6.0)],
        background_interval_s=0.005,
    )
    source.on_block(scope.feed)
    source.open()

    try:
        assert got_frame.wait(timeout=5.0), "worker emitted no frame"
    finally:
        scope.close()
        source.close()

    with lock:
        assert len(frames) >= 1
    assert frames[0].receiver == 0
    assert frames[0].mode == 0
    workers = [t for t in threading.enumerate() if t.name == _WORKER_NAME]
    assert workers == []


def test_frame_callback_exception_is_contained() -> None:
    frames: list[ScopeFrame] = []

    def broken(frame: ScopeFrame) -> None:
        raise RuntimeError("boom")

    scope = _make_scope()
    scope.on_frame(broken)
    source = _make_source(tones=[(100_000.0, -6.0)])
    source.on_block(scope.feed)

    source.open()
    source.pump(1)
    source.close()
    scope.process_pending()  # must contain the callback error

    scope.on_frame(frames.append)
    source.open()
    source.pump(1)
    source.close()
    scope.process_pending()
    scope.close()

    assert len(frames) == 1


@pytest.mark.benchmark
def test_processing_performance_budget() -> None:
    """Per-frame cost at the RTL-SDR operating point (MOR-3154 budget).

    Measures the two thread budgets separately with 2.4 Msps blocks,
    fft_size 4096, pixel_width 689, full span: the enqueue-only ``feed``
    (source reader thread) and the FFT chain per emitted frame (worker
    thread at 20 fps). The MOR-3154 budget is ≤ 25 % of one Pi 4 core
    — 12.5 ms per frame at 20 fps on the Pi 4; this host's measured
    numbers (printed by a deliberate ``-m benchmark`` run) are recorded
    in the PR with the extrapolation.
    """
    n_frames = 200
    blocks: list[IqBlock] = []
    collector_source = _make_source(tones=[(100_000.0, -6.0)], noise_floor_dbfs=-90.0)
    collector_source.on_block(blocks.append)
    collector_source.open()
    collector_source.pump(n_frames)
    collector_source.close()

    # Reader-thread budget: enqueue-only cost of feed().
    feed_scope = _make_scope()
    feed_start = time.perf_counter()
    for block in blocks:
        feed_scope.feed(block)
    feed_s = time.perf_counter() - feed_start
    feed_scope.close()

    # Worker-thread budget: the FFT chain per emitted frame.
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    process_s = 0.0
    for block in blocks:
        scope.feed(block)
        process_start = time.perf_counter()
        scope.process_pending()
        process_s += time.perf_counter() - process_start
    scope.close()

    per_feed_ms = feed_s / n_frames * 1000.0
    per_frame_ms = process_s / n_frames * 1000.0
    print(
        f"\nIqFftScope @2.4 Msps fft=4096: feed={per_feed_ms:.3f} ms/block, "
        f"frame={per_frame_ms:.3f} ms/frame ({len(frames)} frames)"
    )

    # Enqueue must stay far under one fps tick; the FFT chain must stay
    # under the 12.5 ms/frame Pi 4 budget with multi-fold host margin.
    assert len(frames) == n_frames
    assert per_feed_ms < 1.0
    assert per_frame_ms < 8.0


# -- zoom FFT (MOR-3200) ------------------------------------------------------


def _zoom_gap_fixture() -> tuple[int, Callable[[], _ZoomChain], np.ndarray]:
    """A two-stage, off-centre zoom chain and IQ for gap parity (MOR-5787)."""
    rate = 2_400_000
    center = 10_000_000
    view = center + 100_000

    def make() -> _ZoomChain:
        return _ZoomChain(np, center, rate, 20_000, view, decimation=80)

    rng = np.random.default_rng(71)
    n = 200_000
    tone = 0.5 * np.exp(2j * np.pi * 103_000 * np.arange(n) / rate)
    noise = (rng.standard_normal(n) + 1j * rng.standard_normal(n)) * 0.01
    return 80, make, (tone + noise).astype(np.complex64)


def _in_irregular_chunks(chain: _ZoomChain, samples: np.ndarray) -> np.ndarray:
    outputs = []
    start = 0
    sizes = (700, 13, 4096, 1, 999)
    index = 0
    while start < samples.size:
        stop = start + sizes[index % len(sizes)]
        outputs.append(chain.process(samples[start:stop]))
        start, index = stop, index + 1
    return np.concatenate(outputs)


def test_zoom_chain_skip_keeps_decimation_and_nco_phase() -> None:
    decimation, make, samples = _zoom_gap_fixture()
    whole = _in_irregular_chunks(make(), samples)

    gap_start = 40_037  # off the output grid
    gap_end = gap_start + decimation * 1000
    chain = make()
    _in_irregular_chunks(chain, samples[:gap_start])
    chain.skip(gap_end - gap_start)
    tail = _in_irregular_chunks(chain, samples[gap_end:])

    first = math.ceil(gap_end / decimation)
    assert tail.size == whole.size - first
    # Past the filters' startup transient the complex values match the
    # uninterrupted chain, de-rotation phase included.
    np.testing.assert_allclose(tail[40:], whole[first + 40 :], rtol=0, atol=1e-6)


def test_zoom_chain_reset_matches_a_fresh_chain_from_the_first_output() -> None:
    _, make, samples = _zoom_gap_fixture()
    chain = make()
    _in_irregular_chunks(chain, samples[:40_037])
    chain.reset()
    np.testing.assert_allclose(
        _in_irregular_chunks(chain, samples[:60_000]),
        _in_irregular_chunks(make(), samples[:60_000]),
        rtol=0,
        atol=1e-6,
    )


def test_zoom_chain_places_tone_at_view_offset() -> None:
    """A tone at view+7.5 kHz lands in the matching decimated FFT bin."""
    rate = 480_000
    span = 60_000
    center = 1_000_000
    view = 1_010_000  # f_v = +10 kHz
    tone_offset_hz = 17_500.0  # view + 7.5 kHz
    n = 2048

    indices = np.arange(n)
    samples = (0.5 * np.exp(2j * np.pi * tone_offset_hz * indices / rate)).astype(
        np.complex64
    )

    chain = _ZoomChain(np, center, rate, span, view)
    assert chain.decimation == 4  # rate / (1.5 * span) = 5.33 -> 4
    y = np.concatenate(
        [
            chain.process(samples[:700]),
            chain.process(samples[700:1500]),
            chain.process(samples[1500:]),
        ]
    )
    spectrum = np.fft.fftshift(np.fft.fft(y))
    peak_bin = int(np.argmax(np.abs(spectrum)))
    bin_hz = chain.decimated_rate_hz / y.size
    peak_offset_hz = (peak_bin - y.size // 2) * bin_hz
    assert abs(peak_offset_hz - 7_500.0) < 2.0 * bin_hz


def test_zoom_two_tones_1khz_apart_resolved_at_2_4msps_48khz_span() -> None:
    """MOR-3200 headline: real bin-level resolution at the RTL-SDR point."""
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    source = _make_source(
        tones=[(10_000.0, -10.0), (11_000.0, -10.0)],
        noise_floor_dbfs=-95.0,
    )

    _zoom_ticks(scope, source, frames, 2)
    scope.close()

    frame = frames[-1]
    assert frame.out_of_range is False
    assert frame.start_freq_hz == 10_000_000 - 24_000
    assert frame.end_freq_hz == 10_000_000 + 24_000
    assert len(frame.pixels) == 689

    pixels = np.frombuffer(frame.pixels, dtype=np.uint8)
    expected_a = int((10_000 + 24_000) / 48_000 * 689)
    expected_b = int((11_000 + 24_000) / 48_000 * 689)
    peak_a = _peak_pixel(frame, expected_a)
    peak_b = _peak_pixel(frame, expected_b)
    assert abs(peak_a - expected_a) <= 2
    assert abs(peak_b - expected_b) <= 2
    valley = int(np.min(pixels[peak_a + 2 : peak_b - 1]))
    assert valley <= min(pixels[peak_a], pixels[peak_b]) - 20


def test_zoom_frames_are_deterministic_for_equal_input() -> None:
    frames_a: list[ScopeFrame] = []
    frames_b: list[ScopeFrame] = []
    scope_a = _make_scope()
    scope_a.on_frame(frames_a.append)
    scope_a.set_span(48_000)
    scope_b = _make_scope()
    scope_b.on_frame(frames_b.append)
    scope_b.set_span(48_000)

    _zoom_ticks(scope_a, _make_source(tones=[(10_000.0, -10.0)], seed=7), frames_a, 3)
    _zoom_ticks(scope_b, _make_source(tones=[(10_000.0, -10.0)], seed=7), frames_b, 3)
    scope_a.close()
    scope_b.close()

    assert [f.pixels for f in frames_a] == [f.pixels for f in frames_b]


def test_zoom_single_tone_narrow_at_10khz_span() -> None:
    """A single tone stays within ~3 pixels at a 10 kHz span."""
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(10_000)
    source = _make_source(tones=[(1_000.0, -10.0)], noise_floor_dbfs=-95.0)

    _zoom_ticks(scope, source, frames, 2)
    scope.close()

    frame = frames[-1]
    expected = int((1_000 + 5_000) / 10_000 * 689)
    peak = _peak_pixel(frame, expected, window=6)
    assert abs(peak - expected) <= 2

    pixels = np.frombuffer(frame.pixels, dtype=np.uint8)
    # The mapper window for this seeded source is min-span-clamped to
    # AdaptiveLevelMapper's 45 dB default (its raw floor/ceil spread is
    # ~28 dB), so 4 pixel levels are ~1.1 dB — inside the -3 dB point.
    # Counting pixels within that of the peak bounds the -3 dB width.
    near_peak = int(np.count_nonzero(pixels >= pixels[peak] - 4))
    assert near_peak <= 3


def test_zoom_gate_crops_just_above_and_zooms_just_below_rate_eighth() -> None:
    """Spans just above rate/8 take the crop path; just below, zoom.

    Pins the gate at ``rate * _ZOOM_GATE_FRAC``: at 2.4 Msps that is
    exactly 300 kHz. The two paths are told apart by the window: the
    crop path quantises it to whole bins of the full-rate FFT (bin =
    585.9375 Hz, so a 301 kHz span rounds to 257 bins = 150,585.9375 Hz
    half-span), while the zoom path emits the exact requested window.
    """
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(301_000)  # just above 2_400_000 / 8
    source = _make_source(tones=[(100_000.0, -6.0)], noise_floor_dbfs=-95.0)

    _drive(scope, source, frames, 1)
    scope.close()

    assert frames[0].out_of_range is False
    assert len(frames[0].pixels) == 689
    assert frames[0].start_freq_hz == 10_000_000 - 150_586
    assert frames[0].end_freq_hz == 10_000_000 + 150_586

    zoom_frames: list[ScopeFrame] = []
    zoom_scope = _make_scope()
    zoom_scope.on_frame(zoom_frames.append)
    zoom_scope.set_span(299_000)  # just below 2_400_000 / 8
    zoom_source = _make_source(tones=[(100_000.0, -6.0)], noise_floor_dbfs=-95.0)

    _zoom_ticks(zoom_scope, zoom_source, zoom_frames, 2)
    zoom_scope.close()

    frame = zoom_frames[-1]
    assert frame.out_of_range is False
    assert len(frame.pixels) == 689
    assert frame.start_freq_hz == 10_000_000 - 149_500
    assert frame.end_freq_hz == 10_000_000 + 149_500
    # D = 4 there, so per-tick skipping is active: the tone must still
    # land in its pixel (NCO phase stays bin-accurate across skips) and
    # stay strong (no transient smearing inside the window).
    pixels = np.frombuffer(frame.pixels, dtype=np.uint8)
    expected = int((100_000 + 149_500) / 299_000 * 689)
    peak = _peak_pixel(frame, expected, window=6)
    assert abs(peak - expected) <= 2
    assert int(pixels[peak]) - int(np.median(pixels)) >= 40


def test_zoom_view_offset_from_block_center() -> None:
    """Zooming off-centre re-references the spectrum to the view centre."""
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    scope.set_view_center(10_100_000)
    source = _make_source(tones=[(110_000.0, -10.0)], noise_floor_dbfs=-95.0)

    _zoom_ticks(scope, source, frames, 2)
    scope.close()

    frame = frames[-1]
    assert frame.start_freq_hz == 10_100_000 - 24_000
    assert frame.end_freq_hz == 10_100_000 + 24_000
    expected = int((10_000 + 24_000) / 48_000 * 689)
    peak = _peak_pixel(frame, expected)
    assert abs(peak - expected) <= 2


def test_zoom_invert_spectrum_mirrors_peak() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope(invert_spectrum=True)
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    source = _make_source(tones=[(10_000.0, -10.0)], noise_floor_dbfs=-95.0)

    _zoom_ticks(scope, source, frames, 2)
    scope.close()

    expected = int((-10_000 + 24_000) / 48_000 * 689)
    peak = _peak_pixel(frames[-1], expected, window=6)
    assert abs(peak - expected) <= 2


def test_zoom_span_change_rebuilds_window() -> None:
    """Changing the span resets the zoom state and re-frames correctly."""
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    source = _make_source(tones=[(5_000.0, -10.0)], noise_floor_dbfs=-95.0)

    _zoom_ticks(scope, source, frames, 1)
    scope.set_span(20_000)
    n_before = len(frames)
    _zoom_ticks(scope, source, frames, n_before + 2)
    scope.close()

    assert len(frames) == n_before + 2
    frame = frames[-1]
    assert frame.start_freq_hz == 10_000_000 - 10_000
    assert frame.end_freq_hz == 10_000_000 + 10_000
    expected = int((5_000 + 10_000) / 20_000 * 689)
    peak = _peak_pixel(frame, expected)
    assert abs(peak - expected) <= 2


@pytest.mark.parametrize("center,rate", [(11_000_000, 48_000), (10_000_000, 96_000)])
def test_zoom_retune_discards_earlier_geometry_queued_in_same_tick(
    center: int, rate: int
) -> None:
    frames: list[ScopeFrame] = []
    expected: list[ScopeFrame] = []
    scope = _make_scope(fft_size=256, pixel_width=64)
    fresh = _make_scope(fft_size=256, pixel_width=64)
    scope.on_frame(frames.append)
    fresh.on_frame(expected.append)
    scope.set_span(4000)
    fresh.set_span(4000)
    old_samples = np.exp(2j * np.pi * 800 * np.arange(8192) / 48_000).astype(
        np.complex64
    )
    new_samples = (0.01 * np.exp(2j * np.pi * 1200 * np.arange(9216) / rate)).astype(
        np.complex64
    )
    old = IqBlock(old_samples, 10_000_000, 48_000, 0.0)
    first = IqBlock(new_samples[:1024], center, rate, 1.0)
    rest = IqBlock(new_samples[1024:], center, rate, 2.0)
    try:
        scope.feed(old)
        scope.process_pending()
        assert len(frames) == 1
        frames.clear()

        # The new capture alone is too short for a zoom FFT. Samples queued
        # before the retune must not complete its first window.
        scope.feed(old)
        scope.feed(first)
        fresh.feed(first)
        scope.process_pending()
        fresh.process_pending()
        assert frames == expected == []

        scope.feed(rest)
        fresh.feed(rest)
        scope.process_pending()
        fresh.process_pending()
        assert len(frames) == len(expected) == 1
        assert frames[0].pixels
        assert frames == expected
    finally:
        scope.close()
        fresh.close()


def test_zoom_view_center_change_rebuilds_window() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    source = _make_source(tones=[(110_000.0, -10.0)], noise_floor_dbfs=-95.0)

    _zoom_ticks(scope, source, frames, 1)
    scope.set_view_center(10_100_000)
    n_before = len(frames)
    _zoom_ticks(scope, source, frames, n_before + 2)
    scope.close()

    assert len(frames) == n_before + 2
    frame = frames[-1]
    assert frame.start_freq_hz == 10_100_000 - 24_000
    expected = int((10_000 + 24_000) / 48_000 * 689)
    peak = _peak_pixel(frame, expected)
    assert abs(peak - expected) <= 2


def test_zoom_view_outside_iq_window_sets_out_of_range() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    scope.set_view_center(10_000_000 + 2_400_000)
    source = _make_source(tones=[(100_000.0, -6.0)], noise_floor_dbfs=-95.0)

    _zoom_ticks(scope, source, frames, 1)
    scope.close()

    frame = frames[-1]
    assert frame.out_of_range is True
    assert frame.pixels == b""
    assert frame.start_freq_hz == 10_000_000 + 2_400_000 - 24_000
    assert frame.end_freq_hz == 10_000_000 + 2_400_000 + 24_000


def test_zoom_queue_drops_reset_continuity_but_stay_correct() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    source = _make_source(tones=[(10_000.0, -10.0)], noise_floor_dbfs=-95.0)

    source.on_block(scope.feed)
    source.open()
    source.pump(70)  # overflows the 64-slot queue: 6 oldest dropped
    assert scope.dropped_blocks == 6
    source.close()

    _zoom_ticks(scope, source, frames, 2)
    scope.close()

    expected = int((10_000 + 24_000) / 48_000 * 689)
    peak = _peak_pixel(frames[-1], expected)
    assert abs(peak - expected) <= 2


def test_zoom_overflow_resets_stream_and_averaging() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    source = _make_source(tones=[(10_000.0, -10.0)], noise_floor_dbfs=-95.0)

    _zoom_ticks(scope, source, frames, 2)
    source.set_overflow(True)
    source.on_block(scope.feed)
    source.open()
    source.pump(30)
    source.close()
    scope.process_pending()
    n_overflow_frame = len(frames)
    source.set_overflow(False)
    _zoom_ticks(scope, source, frames, n_overflow_frame + 2)
    scope.close()

    expected = int((10_000 + 24_000) / 48_000 * 689)
    peak = _peak_pixel(frames[-1], expected)
    assert abs(peak - expected) <= 2


def test_zoom_tx_freeze_repeats_pixels_and_resumes_clean() -> None:
    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    source = _make_source(tones=[(10_000.0, -10.0)], noise_floor_dbfs=-95.0)

    _zoom_ticks(scope, source, frames, 2)
    frozen_pixels = frames[-1].pixels
    scope.set_tx_active(True)
    _zoom_ticks(scope, source, frames, 4)
    scope.set_tx_active(False)
    _zoom_ticks(scope, source, frames, 6)
    scope.close()

    for frame in frames[2:4]:
        assert frame.out_of_range is True
        assert frame.pixels == frozen_pixels
    assert frames[-1].out_of_range is False
    expected = int((10_000 + 24_000) / 48_000 * 689)
    peak = _peak_pixel(frames[-1], expected)
    assert abs(peak - expected) <= 2


@pytest.mark.benchmark
def test_zoom_processing_performance_budget() -> None:
    """Zoom-path worker cost at the MOR-3200 operating point.

    2.4 Msps FakeIqSource stream, span 48 kHz (D = 30), 20 fps cadence:
    ~29 blocks arrive per worker tick and the zoom path consumes all of
    them. The budget is <= 25 % of one Pi 4 core = 12.5 ms per tick at
    20 fps; this host's measured per-tick number (printed by a
    deliberate ``-m benchmark`` run, extrapolated 5-10x for the Pi 4)
    goes into the PR.
    """
    n_ticks = 200
    blocks_per_tick = 29
    blocks: list[IqBlock] = []
    collector_source = _make_source(
        tones=[(10_000.0, -10.0), (11_000.0, -10.0)], noise_floor_dbfs=-90.0
    )
    collector_source.on_block(blocks.append)
    collector_source.open()
    collector_source.pump(n_ticks * blocks_per_tick)
    collector_source.close()

    frames: list[ScopeFrame] = []
    scope = _make_scope()
    scope.on_frame(frames.append)
    scope.set_span(48_000)
    process_s = 0.0
    for i in range(n_ticks):
        tick = blocks[i * blocks_per_tick : (i + 1) * blocks_per_tick]
        for block in tick:
            scope.feed(block)
        process_start = time.perf_counter()
        scope.process_pending()
        process_s += time.perf_counter() - process_start
    scope.close()

    per_tick_ms = process_s / n_ticks * 1000.0
    print(
        f"\nIqFftScope zoom @2.4 Msps span=48k fft=4096: "
        f"worker={per_tick_ms:.3f} ms/tick, frames={len(frames)}/{n_ticks}"
    )

    # Every warmed tick emits one frame; the zoom chain must stay far
    # under the 12.5 ms/tick Pi 4 budget on this host.
    assert len(frames) >= n_ticks - 2
    assert per_tick_ms < 8.0

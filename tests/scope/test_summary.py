import pytest

from rigplane.scope import summary as scope_summary
from rigplane.scope.models import Coverage, NativeFrame
from rigplane.scope.summary import ScopePeak, summarize_scope_bins

VIEW = Coverage(1_000, 2_000)


def test_flat_floor_has_no_peaks():
    summary = summarize_scope_bins([NativeFrame(0, VIEW, bytes([20] * 10))], VIEW)
    assert summary.noise_floor == 20
    assert (summary.signals_over_6db, summary.signals_over_12db) == (0, 0)
    assert summary.peaks == ()


def test_peaks_use_bin_centres_and_threshold_group_widths():
    pixels = bytes([20, 24, 28, 23, 20, 20, 30, 20, 20, 20])
    summary = summarize_scope_bins([NativeFrame(0, VIEW, pixels)], VIEW)
    assert (summary.signals_over_6db, summary.signals_over_12db) == (2, 2)
    assert summary.peaks == (ScopePeak(1650, 15, 100), ScopePeak(1250, 12, 200))


def test_averages_bins_and_uses_each_frames_scale_before_counting():
    a = bytes([10, 10, 10, 10, 40, 10, 10, 10, 17, 10])
    b = bytes([20, 20, 20, 20, 20, 20, 20, 20, 27, 20])
    frames = [
        NativeFrame(None, VIEW, a, db_per_pixel=0.5),
        NativeFrame(None, VIEW, b, db_per_pixel=1.5),
    ]
    summary = summarize_scope_bins(frames, VIEW)
    assert summary.noise_floor == 15
    assert (summary.signals_over_6db, summary.signals_over_12db) == (2, 0)
    assert summary.peaks == (ScopePeak(1450, 7.5, 100), ScopePeak(1850, 7, 100))


def test_fft_summary_averages_db_with_each_frames_offset(monkeypatch):
    frames = [
        NativeFrame(
            None,
            VIEW,
            bytes([20, 20, 50, 20, 20, 20, 38, 20, 20, 20]),
            db_floor=-100,
            db_per_pixel=0.5,
        ),
        NativeFrame(
            None,
            VIEW,
            bytes([20, 20, 38, 20, 20, 20, 26, 20, 20, 20]),
            db_floor=-110,
            db_per_pixel=1.0,
        ),
        NativeFrame(
            None,
            VIEW,
            bytes([30, 30, 36, 30, 30, 30, 33, 30, 30, 30]),
            db_floor=-150,
            db_per_pixel=2.0,
        ),
    ]
    floor = scope_summary._floor
    floor_inputs = []

    def record_floor(values):
        floor_inputs.append(values)
        return floor(values)

    monkeypatch.setattr(scope_summary, "_floor", record_floor)
    summary = summarize_scope_bins(frames, VIEW)

    # The mean offset cancels from levels above the floor. Check the absolute
    # means too so dropping the offset fails this test.
    assert floor_inputs[-1] == [-90, -90, -75, -90, -90, -90, -83, -90, -90, -90]
    assert summary.noise_floor == pytest.approx(70 / 3)
    assert (summary.signals_over_6db, summary.signals_over_12db) == (2, 1)
    assert summary.peaks == (ScopePeak(1250, 15, 100), ScopePeak(1650, 7, 100))


def test_percentile_interpolates_and_12db_runs_can_split_one_6db_peak():
    pixels = bytes([5, 9, 9, 9, 9, 30, 19, 30, 9, 9])
    summary = summarize_scope_bins(
        [NativeFrame(None, VIEW, pixels, db_per_pixel=1.0)], VIEW
    )
    assert summary.noise_floor == 9
    assert (summary.signals_over_6db, summary.signals_over_12db) == (1, 2)
    assert summary.peaks == (ScopePeak(1550, 21, 300),)
    sloping = summarize_scope_bins(
        [NativeFrame(None, VIEW, bytes(range(10)), db_per_pixel=1.0)], VIEW
    )
    assert sloping.noise_floor == pytest.approx(1.8)


def test_peak_limit_does_not_limit_counts():
    pixels = bytes(value for peak in range(20, 30) for value in (0, peak))
    summary = summarize_scope_bins(
        [NativeFrame(None, VIEW, pixels, db_per_pixel=1.0)], VIEW
    )
    assert (summary.signals_over_6db, summary.signals_over_12db) == (10, 10)
    assert [peak.level_db_over_floor for peak in summary.peaks] == list(
        range(29, 21, -1)
    )


def test_out_of_range_has_no_measured_floor_or_signals():
    summary = summarize_scope_bins([], VIEW, out_of_range=True)
    assert summary.out_of_range
    assert summary.noise_floor is None
    assert summary.peaks == ()
    assert (summary.signals_over_6db, summary.signals_over_12db) == (0, 0)

import pytest

from rigplane.scope.models import View
from rigplane.scope.summary import RENDER_DB_PER_PIXEL, ScopePeak, summarize_scope_bins

VIEW = View(1_000, 2_000)


def test_flat_floor_has_no_peaks():
    summary = summarize_scope_bins([(bytes([20] * 10), RENDER_DB_PER_PIXEL)], VIEW)
    assert summary.noise_floor == 20
    assert (summary.signals_over_6db, summary.signals_over_12db) == (0, 0)
    assert summary.peaks == ()


def test_peaks_use_bin_centres_and_threshold_group_widths():
    pixels = bytes([20, 24, 28, 23, 20, 20, 30, 20, 20, 20])
    summary = summarize_scope_bins([(pixels, RENDER_DB_PER_PIXEL)], VIEW)
    assert (summary.signals_over_6db, summary.signals_over_12db) == (2, 2)
    assert summary.peaks == (ScopePeak(1650, 15, 100), ScopePeak(1250, 12, 200))


def test_averages_bins_and_uses_each_frames_scale_before_counting():
    a = bytes([10, 10, 10, 10, 40, 10, 10, 10, 17, 10])
    b = bytes([20, 20, 20, 20, 20, 20, 20, 20, 27, 20])
    summary = summarize_scope_bins([(a, 0.5), (b, 1.5)], VIEW)
    assert summary.noise_floor == 15
    assert (summary.signals_over_6db, summary.signals_over_12db) == (2, 0)
    assert summary.peaks == (ScopePeak(1450, 7.5, 100), ScopePeak(1850, 7, 100))


def test_percentile_interpolates_and_12db_runs_can_split_one_6db_peak():
    pixels = bytes([5, 9, 9, 9, 9, 30, 19, 30, 9, 9])
    summary = summarize_scope_bins([(pixels, 1.0)], VIEW)
    assert summary.noise_floor == 9
    assert (summary.signals_over_6db, summary.signals_over_12db) == (1, 2)
    assert summary.peaks == (ScopePeak(1550, 21, 300),)
    sloping = summarize_scope_bins([(bytes(range(10)), 1.0)], VIEW)
    assert sloping.noise_floor == pytest.approx(1.8)


def test_peak_limit_does_not_limit_counts():
    pixels = bytes(value for peak in range(20, 30) for value in (0, peak))
    summary = summarize_scope_bins([(pixels, 1.0)], VIEW)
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

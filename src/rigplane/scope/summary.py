"""Relative signal statistics for native scope bins."""

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import groupby

from .models import NativeFrame, View

# Estimate based on the frontend display adjustment (spectrumDisplayAmplitude in
# spectrum-renderer.ts). A fixed scale preserves rankings across bands on the same radio.
# Absolute dB values are approximate.
ICOM_SCOPE_DB_PER_STEP_ESTIMATE = 60 / 40


@dataclass(frozen=True)
class ScopePeak:
    freq_hz: float
    level_db_over_floor: float
    width_hz: float


@dataclass(frozen=True)
class ScopeBinSummary:
    noise_floor: float | None
    signals_over_6db: int
    signals_over_12db: int
    peaks: tuple[ScopePeak, ...]
    out_of_range: bool


def _floor(values: list[float]) -> float:
    ordered = sorted(values)
    index = (len(ordered) - 1) / 5
    left = int(index)
    return ordered[left] + (index - left) * (
        ordered[min(left + 1, len(ordered) - 1)] - ordered[left]
    )


def _peak_groups(
    levels: list[float], threshold: float
) -> list[list[tuple[int, float]]]:
    return [
        list(group)
        for above, group in groupby(enumerate(levels), key=lambda b: b[1] >= threshold)
        if above
    ]


def summarize_scope_bins(
    frames: Sequence[NativeFrame], view: View, *, out_of_range: bool = False
) -> ScopeBinSummary:
    """Average equal-width native frames covering the same view."""
    if out_of_range:
        return ScopeBinSummary(None, 0, 0, (), True)
    if not frames or not frames[0].pixels:
        raise ValueError("an in-range summary requires at least one populated frame")

    columns = zip(*(frame.pixels or b"" for frame in frames), strict=True)
    scales = [
        (frame.db_floor, frame.db_per_pixel or ICOM_SCOPE_DB_PER_STEP_ESTIMATE)
        for frame in frames
    ]
    raw_means: list[float] = []
    db_means: list[float] = []
    for column in columns:
        raw_means.append(sum(column) / len(frames))
        db_means.append(
            sum(floor + pixel * scale for pixel, (floor, scale) in zip(column, scales))
            / len(frames)
        )
    noise_floor, db_floor = _floor(raw_means), _floor(db_means)
    levels = [value - db_floor for value in db_means]
    groups = _peak_groups(levels, 6)
    strongest = [(max(group, key=lambda b: b[1]), len(group)) for group in groups]
    strongest.sort(key=lambda peak: -peak[0][1])
    bin_hz = (view.end_hz - view.start_hz) / len(levels)
    peaks = tuple(
        ScopePeak(
            view.start_hz + (index + 0.5) * bin_hz, round(level, 1), width * bin_hz
        )
        for (index, level), width in strongest[:8]
    )
    return ScopeBinSummary(
        noise_floor, len(groups), len(_peak_groups(levels, 12)), peaks, False
    )

"""Tests for rigplane.sdr.decimator — shared translate-decimate-rotate (MOR-5787)."""

from __future__ import annotations

import dataclasses
import math

import numpy as np
import numpy.typing as npt
import pytest

from rigplane.sdr.decimator import (
    DecimStage,
    DecimatorPlan,
    DecimatorStagePlan,
    TranslatingDecimator,
    kaiser_lowpass,
    kaiser_tap_count,
    translate_taps,
)


def test_kaiser_lowpass_is_odd_length_with_unity_dc_gain() -> None:
    for fs, fp, sb in [(48_000, 1_000, 2_000), (2_400_000, 24_000, 240_000)]:
        taps = kaiser_lowpass(np, fs, fp, sb)
        assert taps.dtype == np.float64 and taps.ndim == 1
        assert taps.size % 2 == 1
        assert taps.size == kaiser_tap_count(fs, fp, sb) >= 7
        assert float(taps.sum()) == pytest.approx(1.0, abs=1e-12)


def test_translate_taps_zero_keeps_values_and_nonzero_rotates() -> None:
    taps = kaiser_lowpass(np, 48_000, 1_000, 2_000)
    plain = translate_taps(np, taps, 0.0)
    assert plain.dtype == np.complex64
    np.testing.assert_array_equal(plain, taps.astype(np.complex64))

    rad_per_tap = 0.125
    moved = translate_taps(np, taps, rad_per_tap)
    assert moved.dtype == np.complex64 and moved.ndim == plain.ndim == 1
    np.testing.assert_allclose(np.abs(moved), np.abs(taps), rtol=1e-6, atol=1e-15)
    unit = translate_taps(np, np.ones(5), 0.25)
    np.testing.assert_allclose(
        unit, np.exp(0.25j * np.arange(5)), rtol=1e-6, atol=1e-12
    )


def test_decim_stage_matches_reference_across_chunk_boundaries() -> None:
    """The polyphase stage equals direct decimated convolution, chunked."""
    rng = np.random.default_rng(11)
    taps = rng.standard_normal(9) + 1j * rng.standard_normal(9)
    x = (rng.standard_normal(37) + 1j * rng.standard_normal(37)).astype(np.complex64)
    factor = 4

    stage = DecimStage(np, taps.astype(np.complex64), factor)
    outs = np.concatenate(
        [stage.process(x[:10])[0], stage.process(x[10:20])[0], stage.process(x[20:])[0]]
    )

    xpad = np.concatenate((np.zeros(8, dtype=x.dtype), x))
    windows = np.lib.stride_tricks.sliding_window_view(xpad, len(taps))
    expected = windows[::factor] @ taps[::-1]

    assert outs.size == expected.size
    np.testing.assert_allclose(outs, expected, rtol=1e-5, atol=1e-5)


def test_decim_stage_skip_restarts_values_and_advances_indices() -> None:
    """skip() gives fresh-stage outputs but elapsed-time indices."""
    rng = np.random.default_rng(23)
    taps = rng.standard_normal(7) + 1j * rng.standard_normal(7)
    x = (rng.standard_normal(64) + 1j * rng.standard_normal(64)).astype(np.complex64)
    factor = 4

    skipped = DecimStage(np, taps.astype(np.complex64), factor)
    skipped.process(x[:16])
    skipped.skip(20)  # multiple of factor
    tail, first_index = skipped.process(x[36:])

    fresh = DecimStage(np, taps.astype(np.complex64), factor)
    fresh_tail, fresh_first = fresh.process(x[36:])

    np.testing.assert_allclose(tail, fresh_tail, rtol=1e-5, atol=1e-5)
    assert fresh_first == 0
    # 16 processed + 20 skipped samples = 36 elapsed; the next output
    # window ends at index ceil(36 / 4) = 9.
    assert first_index == 9


def test_decim_stage_reset_restarts_the_epoch() -> None:
    rng = np.random.default_rng(31)
    taps = (rng.standard_normal(7) + 1j * rng.standard_normal(7)).astype(np.complex64)
    x = (rng.standard_normal(64) + 1j * rng.standard_normal(64)).astype(np.complex64)

    stage = DecimStage(np, taps, 3)
    stage.process(x[:20])
    stage.reset()
    restarted, first = stage.process(x)

    fresh, fresh_first = DecimStage(np, taps, 3).process(x)
    assert first == fresh_first == 0
    np.testing.assert_array_equal(restarted, fresh)


def _reference_translate_decimate(
    samples: np.ndarray, taps: np.ndarray, factor: int, offset_hz: float, rate: float
) -> np.ndarray:
    """Full-rate mix, FIR, decimate — no tap folding, no index bookkeeping."""
    mixed = samples * np.exp(-2j * np.pi * offset_hz * np.arange(samples.size) / rate)
    return np.convolve(mixed, taps, mode="full")[: samples.size : factor]


def test_executor_matches_full_rate_reference_two_stages() -> None:
    """DemodCore-style plan: translated first stage, rotate, plain second."""
    rate = 2_000_000
    offset_hz = 7_100.0
    rng = np.random.default_rng(41)
    samples = np.asarray(
        (rng.standard_normal(rate // 20) + 1j * rng.standard_normal(rate // 20)) * 0.1,
        dtype=np.complex64,
    )
    taps1 = kaiser_lowpass(np, rate, 3_000.0, 50_000 * 0.49)
    taps2 = kaiser_lowpass(np, rate / 8, 3_000.0, (rate / 40) * 0.49)
    plan = DecimatorPlan(
        (
            DecimatorStagePlan(
                translate_taps(np, taps1, 2 * math.pi * offset_hz / rate), 8
            ),
            DecimatorStagePlan(taps2, 5),
        ),
        rotate_after=0,
        rotation_step_rad=-2 * math.pi * offset_hz * 8 / rate,
    )
    executor = TranslatingDecimator(np, plan)
    actual = np.concatenate(
        [executor.process(samples[i : i + 777]) for i in range(0, samples.size, 777)]
    )

    first_pass = _reference_translate_decimate(samples, taps1, 8, offset_hz, rate)
    expected = np.convolve(first_pass, taps2, mode="full")[: first_pass.size : 5]
    assert actual.dtype == np.complex64
    np.testing.assert_allclose(actual, expected, atol=1e-5, rtol=1e-5)


def test_executor_rotation_placement_is_equivalent() -> None:
    """Zoom-style (translate both stages, rotate last) equals DemodCore-style.

    Folding the phasor into stage 2's taps and rotating at its output
    rate is the same linear time-varying system as rotating at stage 1's
    output and filtering with plain stage 2 taps.
    """
    rate = 480_000
    offset_hz = 17_300.0
    rng = np.random.default_rng(43)
    samples = np.asarray(
        (rng.standard_normal(24_000) + 1j * rng.standard_normal(24_000)) * 0.1,
        dtype=np.complex64,
    )
    taps1 = kaiser_lowpass(np, rate, 20_000.0, 0.49 * rate / 6)
    taps2 = kaiser_lowpass(np, rate / 6, 20_000.0, 0.49 * rate / 30)
    early = TranslatingDecimator(
        np,
        DecimatorPlan(
            (
                DecimatorStagePlan(
                    translate_taps(np, taps1, 2 * math.pi * offset_hz / rate), 6
                ),
                DecimatorStagePlan(taps2, 5),
            ),
            rotate_after=0,
            rotation_step_rad=-2 * math.pi * offset_hz * 6 / rate,
        ),
    )
    late = TranslatingDecimator(
        np,
        DecimatorPlan(
            (
                DecimatorStagePlan(
                    translate_taps(np, taps1, 2 * math.pi * offset_hz / rate), 6
                ),
                DecimatorStagePlan(
                    translate_taps(np, taps2, 2 * math.pi * offset_hz * 6 / rate), 5
                ),
            ),
            rotate_after=1,
            rotation_step_rad=-2 * math.pi * offset_hz * 30 / rate,
        ),
    )
    np.testing.assert_allclose(
        late.process(samples), early.process(samples), atol=1e-5, rtol=1e-5
    )


def _two_stage_plan(rate: int, offset_hz: float) -> DecimatorPlan:
    """Factors 3 and 4, rotation after the second stage (total 12)."""
    taps1 = kaiser_lowpass(np, rate, 2_000.0, 0.49 * rate / 3)
    taps2 = kaiser_lowpass(np, rate / 3, 2_000.0, 0.49 * rate / 12)
    return DecimatorPlan(
        (
            DecimatorStagePlan(
                translate_taps(np, taps1, 2 * math.pi * offset_hz / rate), 3
            ),
            DecimatorStagePlan(
                translate_taps(np, taps2, 2 * math.pi * offset_hz * 3 / rate), 4
            ),
        ),
        rotate_after=1,
        rotation_step_rad=-2 * math.pi * offset_hz * 12 / rate,
    )


def _noise(seed: int, count: int) -> npt.NDArray[np.complex64]:
    rng = np.random.default_rng(seed)
    return np.asarray(
        (rng.standard_normal(count) + 1j * rng.standard_normal(count)) * 0.1,
        dtype=np.complex64,
    )


def test_executor_skip_keeps_decimation_and_rotation_phase() -> None:
    """After a skip, outputs match the uninterrupted run at the same indices."""
    plan = _two_stage_plan(96_000, 11_000.0)
    samples = _noise(47, 48_000)
    whole = TranslatingDecimator(np, plan).process(samples)

    gap_start = 16_006  # off both output grids
    gap_end = gap_start + 12 * 1333  # the gap is a multiple of 3 * 4
    skipped = TranslatingDecimator(np, plan)
    head = skipped.process(samples[:gap_start])
    skipped.skip(gap_end - gap_start)
    tail = skipped.process(samples[gap_end:])

    first = math.ceil(gap_end / 12)
    assert head.size == math.ceil(gap_start / 12)
    assert tail.size == whole.size - first
    np.testing.assert_allclose(head, whole[: head.size], rtol=0, atol=1e-6)
    # The tail starts with the filters' startup transient; past it the
    # values match the uninterrupted run, NCO phase included.
    np.testing.assert_allclose(tail[64:], whole[first + 64 :], rtol=0, atol=1e-6)


def test_executor_reset_restarts_every_stage() -> None:
    plan = _two_stage_plan(96_000, 11_000.0)
    samples = _noise(53, 4_000)
    executor = TranslatingDecimator(np, plan)
    executor.process(samples[:1_003])
    executor.skip(384)
    executor.reset()
    np.testing.assert_array_equal(
        executor.process(samples), TranslatingDecimator(np, plan).process(samples)
    )


def test_shared_interface_output_dtypes() -> None:
    plan = _two_stage_plan(96_000, 11_000.0)
    out = TranslatingDecimator(np, plan).process(_noise(61, 120))
    assert out.dtype == np.complex64 and out.ndim == 1
    taps = kaiser_lowpass(np, 48_000, 1_000.0, 4_000.0)
    real = np.ones(64, dtype=np.float64)
    filtered, _ = DecimStage(np, taps, 1).process(real)
    assert filtered.dtype == np.complex128 and filtered.shape == real.shape


def test_executor_empty_block_emits_nothing() -> None:
    plan = DecimatorPlan(
        (DecimatorStagePlan(kaiser_lowpass(np, 48_000, 1_000.0, 4_000.0), 4),),
        rotate_after=0,
        rotation_step_rad=0.05,
    )
    executor = TranslatingDecimator(np, plan)
    empty = np.empty(0, dtype=np.complex64)
    assert executor.process(empty).size == 0
    executor.skip(0)
    rng = np.random.default_rng(59)
    block = np.asarray(rng.standard_normal(100) * 0.1, dtype=np.complex64)
    assert executor.process(block).size == 100 // 4


def test_plans_are_frozen_dataclasses() -> None:
    stage = DecimatorStagePlan(np.ones(7, dtype=np.complex64), 2)
    plan = DecimatorPlan((stage,), rotate_after=0, rotation_step_rad=0.0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        stage.factor = 3  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        plan.rotate_after = 1  # type: ignore[misc]

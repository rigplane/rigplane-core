"""Streaming frequency translation and FIR decimation for receive IQ."""

from __future__ import annotations

import math

import numpy as np
import numpy.typing as npt

from rigplane.sdr.decimator import (
    DecimatorPlan,
    DecimatorStagePlan,
    TranslatingDecimator,
    kaiser_lowpass,
    kaiser_tap_count,
    translate_taps,
)


class DemodCore:
    """Translate complex64 IQ to baseband and decimate, retaining state per block.

    ``process`` accepts a one-dimensional complex64 array and returns a
    complex64 array at ``output_rate_hz``. Blocks must be contiguous; construct
    a new instance for a discontinuity. The first output includes FIR startup.
    """

    def __init__(self, sample_rate_hz: int, offset_hz: float, width_hz: float) -> None:
        if sample_rate_hz < 48_000 or not math.isfinite(offset_hz):
            raise ValueError("invalid sample rate or offset")
        if not math.isfinite(width_hz) or width_hz <= 0:
            raise ValueError("invalid passband width")
        target_rate = max(48_000, width_hz * 2.5)
        self.factor = max(1, int(sample_rate_hz // target_rate))
        self.output_rate_hz = sample_rate_hz / self.factor
        stop = min(self.output_rate_hz, target_rate) * 0.49
        passed = min(width_hz * 1.05, stop * 0.8)
        first_factor = self.factor
        best_cost = kaiser_tap_count(sample_rate_hz, passed, stop) / self.factor
        for factor in range(2, self.factor):
            if self.factor % factor:
                continue
            intermediate_rate = sample_rate_hz / factor
            cost = (
                kaiser_tap_count(sample_rate_hz, passed, intermediate_rate * 0.49)
                / factor
                + kaiser_tap_count(intermediate_rate, passed, stop) / self.factor
            )
            if cost < best_cost:
                first_factor, best_cost = factor, cost
        first_stop = (
            stop
            if first_factor == self.factor
            else sample_rate_hz / first_factor * 0.49
        )
        taps = kaiser_lowpass(np, sample_rate_hz, passed, first_stop)
        self.tail_input_samples = int(taps.size) - 1
        # The translation is folded into the first stage's taps; the
        # de-rotation runs at that stage's output rate.
        stages = [
            DecimatorStagePlan(
                translate_taps(np, taps, 2 * math.pi * offset_hz / sample_rate_hz),
                first_factor,
            )
        ]
        if first_factor != self.factor:
            second_taps = kaiser_lowpass(
                np, sample_rate_hz / first_factor, passed, stop
            )
            self.tail_input_samples += (int(second_taps.size) - 1) * first_factor
            stages.append(DecimatorStagePlan(second_taps, self.factor // first_factor))
        self._decimator = TranslatingDecimator(
            np,
            DecimatorPlan(
                tuple(stages),
                rotate_after=0,
                rotation_step_rad=-2
                * math.pi
                * offset_hz
                * first_factor
                / sample_rate_hz,
            ),
        )

    def process(self, samples: npt.NDArray[np.complex64]) -> npt.NDArray[np.complex64]:
        """Process one IQ block, preserving FIR history and oscillator phase."""
        if samples.ndim != 1 or samples.dtype != np.complex64:
            raise ValueError("IQ samples must be one-dimensional complex64")
        return self._decimator.process(samples)

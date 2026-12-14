"""Streaming frequency translation and FIR decimation for receive IQ."""

from __future__ import annotations

import math

import numpy as np
import numpy.typing as npt

from rigplane.sdr.iq_scope import _DecimStage, _kaiser_lowpass, _translate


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
        self.factor = max(1, sample_rate_hz // 48_000)
        self.output_rate_hz = sample_rate_hz / self.factor
        stop = min(self.output_rate_hz / 2 * 0.98, 48_000 / 2 * 0.98)
        passed = min(width_hz * 1.05, stop * 0.8)
        taps = _kaiser_lowpass(np, sample_rate_hz, passed, stop)
        self._filter = _DecimStage(
            np,
            _translate(np, taps, 2 * math.pi * offset_hz / sample_rate_hz),
            self.factor,
        )
        self._rotation = -2 * math.pi * offset_hz * self.factor / sample_rate_hz

    def process(self, samples: npt.NDArray[np.complex64]) -> npt.NDArray[np.complex64]:
        """Process one IQ block, preserving FIR history and oscillator phase."""
        if samples.ndim != 1 or samples.dtype != np.complex64:
            raise ValueError("IQ samples must be one-dimensional complex64")
        filtered, first = self._filter.process(samples)
        phase = self._rotation * np.arange(first, first + filtered.size)
        return np.asarray(filtered * np.exp(1j * phase), dtype=np.complex64)

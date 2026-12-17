"""Shared translate–decimate–rotate execution for IQ streams (MOR-5787).

Both the panorama zoom (``iq_scope._ZoomChain``) and the offline
demodulator (``demod_core.DemodCore``) translate IQ by a complex NCO,
FIR-filter and decimate it, and rotate the decimated outputs back. The
mix is folded into the FIR taps — each stage's taps are pre-multiplied
by the NCO phasor at the tap's sample offset — and the inverse phasor is
applied once per output, so no full-rate NCO multiplication runs.
Absolute (per-epoch) sample indices keep the NCO phase continuous across
blocks by construction; any residual phase offset is a constant rotation
that leaves FFT bin magnitudes unchanged.

This module owns the Kaiser tap design (:func:`kaiser_lowpass`), the tap
translation (:func:`translate_taps`), the polyphase decimation stage
(:class:`DecimStage`) and the staged executor
(:class:`TranslatingDecimator`). Each caller keeps its own planning
(decimation factors, stage split, pass/stop bands) expressed as a
:class:`DecimatorPlan`, plus its own tail/startup and output-history
policy.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeAlias

if TYPE_CHECKING:
    # NumPy is imported for types only; callers pass the module as ``np``.
    # Every array at this interface is one-dimensional, hence ``tuple[int]``.
    import numpy

    #: IQ block.
    IqSamples: TypeAlias = numpy.ndarray[tuple[int], numpy.dtype[numpy.complex64]]
    #: Real block (the demodulator's FM multiplex).
    RealSamples: TypeAlias = (
        numpy.ndarray[tuple[int], numpy.dtype[numpy.float32]]
        | numpy.ndarray[tuple[int], numpy.dtype[numpy.float64]]
    )
    #: Stage output; complex128 only for float64 input.
    ComplexSamples: TypeAlias = (
        numpy.ndarray[tuple[int], numpy.dtype[numpy.complex64]]
        | numpy.ndarray[tuple[int], numpy.dtype[numpy.complex128]]
    )
    #: Designed (real) FIR coefficients.
    RealTaps: TypeAlias = numpy.ndarray[tuple[int], numpy.dtype[numpy.float64]]
    #: FIR coefficients with the NCO translation folded in.
    ComplexTaps: TypeAlias = numpy.ndarray[tuple[int], numpy.dtype[numpy.complex64]]
    #: Coefficients a stage accepts.
    Taps: TypeAlias = RealTaps | ComplexTaps

__all__ = [
    "DecimStage",
    "DecimatorPlan",
    "DecimatorStagePlan",
    "TranslatingDecimator",
    "kaiser_lowpass",
    "kaiser_tap_count",
    "translate_taps",
]

# Kaiser design: stopband A = beta / 0.1102 + 8.7 dB, tap estimate
# N ≈ (A - 7.95) / (2.285 * transition_rad); combined into one constant.
_KAISER_BETA = 5.0
_KAISER_TAPS_PER_RAD = 20.2
_MIN_TAPS = 7


def kaiser_tap_count(fs: float, fp: float, sb: float) -> int:
    """Kaiser tap estimate for a low-pass with passband ``fp``, stopband ``sb``."""
    delta_omega = 2.0 * math.pi * (sb - fp) / fs
    n = int(math.ceil(_KAISER_TAPS_PER_RAD / delta_omega)) + 1
    if n % 2 == 0:
        n += 1
    return max(n, _MIN_TAPS)


def kaiser_lowpass(np: Any, fs: float, fp: float, sb: float) -> RealTaps:
    """Windowed-sinc low-pass (Kaiser window), odd length, unity DC gain."""
    n = kaiser_tap_count(fs, fp, sb)
    k = np.arange(n) - (n - 1) / 2.0
    fc = 0.5 * (fp + sb) / fs
    taps = (2.0 * fc) * np.sinc(2.0 * fc * k) * np.kaiser(n, _KAISER_BETA)
    normalized: RealTaps = taps / taps.sum()
    return normalized


def translate_taps(np: Any, taps: RealTaps, rad_per_tap: float) -> ComplexTaps:
    """Multiply ``taps`` by the NCO phasor e^{+j*rad_per_tap*k} at tap k."""
    if rad_per_tap == 0.0:
        return taps.astype(np.complex64)
    phasor = np.exp(1j * rad_per_tap * np.arange(taps.size))
    translated: ComplexTaps = (taps * phasor).astype(np.complex64)
    return translated


class DecimStage:
    """One polyphase FIR decimation stage with carried filter state.

    Computes ``y[m] = sum_k taps[k] * x[m * factor - k]`` (with ``x[j] = 0``
    for ``j < 0`` at stream start) for every output index whose window
    ends inside the samples seen so far. Only the kept outputs are
    evaluated: one row-dot per output against a sliding-window view, so
    the cost is ``outputs * taps`` rather than ``inputs * taps``.
    """

    def __init__(self, np: Any, taps: Taps, factor: int) -> None:
        self._np = np
        self._rev = np.ascontiguousarray(taps[::-1]).astype(np.complex64)
        self._factor = factor
        self._tail = np.zeros(max(self._rev.size - 1, 0), dtype=np.complex64)
        self._in_count = 0
        self._next_out = 0

    def reset(self) -> None:
        """Restart the stream epoch: zero history, output index 0."""
        self._tail = self._np.zeros(
            max(self._rev.size - 1, 0), dtype=self._np.complex64
        )
        self._in_count = 0
        self._next_out = 0

    def skip(self, count: int) -> None:
        """Advance the epoch past ``count`` samples without filtering them.

        Filter history is dropped (the next outputs carry a startup
        transient), but sample and output indices stay true to elapsed
        time, so the decimation phase and the caller's per-output NCO
        rotation stay continuous.
        """
        if count <= 0:
            return
        self._in_count += count
        self._next_out = (self._in_count + self._factor - 1) // self._factor
        self._tail = self._np.zeros(
            max(self._rev.size - 1, 0), dtype=self._np.complex64
        )

    def process(self, samples: IqSamples | RealSamples) -> tuple[ComplexSamples, int]:
        """Filter and decimate one contiguous block.

        Returns ``(outputs, first_output_index)`` where ``first_output_index``
        is the absolute (per-epoch) index of ``outputs[0]``.
        """
        np = self._np
        length = self._rev.size
        factor = self._factor
        start_in = self._in_count
        count = samples.size
        ext = np.concatenate((self._tail, samples))
        if length > 1:
            self._tail = ext[-(length - 1) :]
        self._in_count = start_in + count

        first = self._next_out
        last = (start_in + count - 1) // factor
        if last < first:
            return np.empty(0, dtype=np.complex64), first
        windows = np.lib.stride_tricks.sliding_window_view(ext, length)
        outs = (
            windows[first * factor - start_in : last * factor - start_in + 1 : factor]
            @ self._rev
        )
        self._next_out = last + 1
        return outs, first


@dataclass(frozen=True)
class DecimatorStagePlan:
    """One decimation stage: FIR taps and the integer decimation factor.

    ``taps`` are the stage's coefficients with any NCO translation
    already folded in (:func:`translate_taps`); real or complex, the
    stage normalizes them to complex64.
    """

    taps: Taps
    factor: int


@dataclass(frozen=True)
class DecimatorPlan:
    """A staged translate–decimate–rotate execution plan.

    Stages run in order, each at the previous stage's output rate.
    Outputs of stage ``rotate_after`` are multiplied by
    ``exp(1j * rotation_step_rad * m)`` with ``m`` the absolute
    (per-epoch) output index of that stage — the inverse NCO phasor for
    the translation folded into the taps.
    """

    stages: tuple[DecimatorStagePlan, ...]
    rotate_after: int
    rotation_step_rad: float


class TranslatingDecimator:
    """Execute a :class:`DecimatorPlan` over contiguous complex64 blocks."""

    def __init__(self, np: Any, plan: DecimatorPlan) -> None:
        self._np = np
        self._stages = tuple(
            DecimStage(np, stage.taps, stage.factor) for stage in plan.stages
        )
        self._factors = tuple(stage.factor for stage in plan.stages)
        self._rotate_after = plan.rotate_after
        self._rotation_step = plan.rotation_step_rad

    def process(self, samples: IqSamples) -> IqSamples:
        """Filter, decimate and de-rotate one contiguous complex64 block."""
        np = self._np
        block: Any = samples
        for index, stage in enumerate(self._stages):
            block, first = stage.process(block)
            if block.size == 0:
                break
            if index == self._rotate_after:
                rot = np.exp(
                    1j * (self._rotation_step * np.arange(first, first + block.size))
                )
                block = (block * rot).astype(np.complex64)
        result: IqSamples = block
        return result

    def skip(self, count: int) -> None:
        """Advance past ``count`` input samples without filtering them.

        ``count`` must be a multiple of the total decimation so every
        stage's sample and output indices stay integer. Filter history
        is dropped (the next outputs carry the startup transient) while
        sample and output indices stay true to elapsed time, so the
        decimation phase and the de-rotation phase survive the gap.
        """
        if count <= 0:
            return
        for stage, factor in zip(self._stages, self._factors):
            stage.skip(count)
            count //= factor

    def reset(self) -> None:
        """Restart every stage's stream epoch (filter state, indices)."""
        for stage in self._stages:
            stage.reset()

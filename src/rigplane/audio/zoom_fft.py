"""Streaming zoom FFT for mono PCM16 audio.

Frequencies are always PCM audio Hz in ascending order. The caller maps them
onto RF, including reversing the axis for LSB. Times are seconds since reset,
measured at the end of each fully supported window in input sample time.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from rigplane.dsp.decimator import (
    DecimatorPlan,
    DecimatorStagePlan,
    TranslatingDecimator,
    kaiser_lowpass,
    translate_taps,
)


@dataclass(frozen=True)
class ZoomSpectrum:
    frequencies_hz: npt.NDArray[np.float64]
    db: npt.NDArray[np.float64]
    true_bin_count: int
    time_s: float
    first_valid_time_s: float
    inband_db: npt.NDArray[np.float64]


# Fast CW attack (MOR-5985): a 265 ms aperture left the first 60 ms dit
# about 6.5 dB below steady. With an 85 ms aperture over 34 phases at 30 fps,
# CW 50/100/500 measured 0.57-0.78 dB below steady at the median phase and
# 1.67-1.98 dB below at worst.
_MAX_APERTURE_S = 0.085


class AudioZoomFft:
    """Analyse a bounded audio band; input is contiguous mono PCM16 samples.

    ``analysis_low_hz`` and ``analysis_high_hz`` include skirts. The usable
    bounds identify the independent bins used for level estimation. A new
    instance or reset is required whenever these facts change.
    """

    def __init__(
        self,
        sample_rate: int,
        analysis_low_hz: float,
        analysis_high_hz: float,
        usable_low_hz: float,
        usable_high_hz: float,
        fps: float = 20,
    ) -> None:
        values = (analysis_low_hz, analysis_high_hz, usable_low_hz, usable_high_hz)
        if (
            sample_rate <= 0
            or not all(math.isfinite(v) for v in values)
            or not 0
            <= analysis_low_hz
            <= usable_low_hz
            < usable_high_hz
            <= analysis_high_hz
            <= sample_rate / 2
        ):
            raise ValueError("invalid audio analysis or usable bounds")
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError("invalid audio analysis or usable bounds")
        self._fps = fps
        self.sample_rate = sample_rate
        self._low, self._high = analysis_low_hz, analysis_high_hz
        self._usable_low, self._usable_high = usable_low_hz, usable_high_hz
        self._center = (self._low + self._high) / 2
        width = self._high - self._low
        self.decimation = max(1, math.floor(sample_rate / (3 * width)))
        rate = sample_rate / self.decimation
        # The aperture is a constant 85 ms at every width: the 0.08533 s
        # lower bound already exceeds _MAX_APERTURE_S, so min() picks the cap.
        aperture = min(
            _MAX_APERTURE_S,
            max(0.0853333333333, 256 / (usable_high_hz - usable_low_hz)),
        )
        self.window_samples = max(2, round(rate * aperture))
        self._window: npt.NDArray[np.float32] = np.hanning(self.window_samples).astype(
            np.float32
        )
        # Padding smooths the display, not the independent resolution: at
        # least 4x the window and at least 1024 points, so a narrow band
        # still carries a few hundred padded samples across its width.
        target = max(4 * self.window_samples, 1024)
        self._fft_size = 1 << (target - 1).bit_length()
        if self.decimation > 1:
            taps = kaiser_lowpass(np, sample_rate, width / 2, rate - width / 2)
        else:
            taps = np.ones(1, dtype=np.float64)
        radians = 2 * math.pi * self._center / sample_rate
        self._decimator = TranslatingDecimator(
            np,
            DecimatorPlan(
                (
                    DecimatorStagePlan(
                        translate_taps(np, taps, radians), self.decimation
                    ),
                ),
                rotate_after=0,
                rotation_step_rad=-radians * self.decimation,
            ),
        )
        self._first_supported = math.ceil((len(taps) - 1) / self.decimation)
        self._first_end = self._first_supported + self.window_samples - 1
        self.first_valid_time_s = (self._first_end * self.decimation + 1) / sample_rate
        offsets = np.fft.fftshift(np.fft.fftfreq(self._fft_size, d=1 / rate))
        frequencies = offsets + self._center
        self._mask = (frequencies >= self._low) & (frequencies <= self._high)
        self._frequencies = frequencies[self._mask]
        true_freq = (
            np.fft.fftshift(np.fft.fftfreq(self.window_samples, d=1 / rate))
            + self._center
        )
        self.true_bin_count = int(
            np.count_nonzero(
                (true_freq >= usable_low_hz) & (true_freq <= usable_high_hz)
            )
        )
        self._usable_mask = (self._frequencies >= usable_low_hz) & (
            self._frequencies <= usable_high_hz
        )
        # Fixed-size decimator blocks (eight outputs each) make the FIR
        # arithmetic independent of how the caller chunked the PCM.
        self._block_samples = self.decimation * 8
        self._pending: npt.NDArray[np.complex64] = np.empty(0, dtype=np.complex64)
        self.reset()

    def reset(self) -> None:
        """Discard mixer, filter, window and cadence history."""
        self._decimator.reset()
        self._pending = np.empty(0, dtype=np.complex64)
        self._output_count = 0
        self._buffer: npt.NDArray[np.complex64] = np.empty(0, dtype=np.complex64)
        self._buffer_start = 0
        self._next_end = self._first_end
        self._frame_number = 0

    def feed(self, pcm: npt.NDArray[np.int16]) -> list[ZoomSpectrum]:
        """Consume a PCM chunk and return every due analysis in sample order."""
        if pcm.ndim != 1 or pcm.dtype != np.int16:
            raise ValueError("expected a one-dimensional PCM16 array")
        converted = (pcm.astype(np.float32) / 32768).astype(np.complex64)
        combined = np.concatenate((self._pending, converted))
        usable = combined.size // self._block_samples * self._block_samples
        self._pending = combined[usable:].copy()
        parts = [
            self._decimator.process(combined[start : start + self._block_samples])
            for start in range(0, usable, self._block_samples)
        ]
        data = np.concatenate(parts) if parts else np.empty(0, dtype=np.complex64)
        if data.size:
            if not self._buffer.size:
                self._buffer_start = self._output_count
            self._buffer = np.concatenate((self._buffer, data))
            self._output_count += data.size
        results: list[ZoomSpectrum] = []
        last = self._buffer_start + self._buffer.size - 1
        while self._next_end <= last:
            start = self._next_end - self.window_samples + 1 - self._buffer_start
            windowed = self._buffer[start : start + self.window_samples] * self._window
            spectrum = np.fft.fftshift(np.fft.fft(windowed, n=self._fft_size))
            magnitude = np.abs(spectrum[self._mask]) / self._window.sum()
            with np.errstate(divide="ignore"):
                db = 20 * np.log10(magnitude)
            # Level percentiles come from the padded samples inside the
            # usable band, never from the analysis skirts around it. The
            # estimation copy is floored so digital silence stays finite.
            inband_db = np.maximum(db[self._usable_mask], -280.0)
            results.append(
                ZoomSpectrum(
                    self._frequencies.copy(),
                    db,
                    self.true_bin_count,
                    (self._next_end * self.decimation + 1) / self.sample_rate,
                    self.first_valid_time_s,
                    inband_db,
                )
            )
            self._frame_number += 1
            # Schedule at the configured rate in input time, avoiding drift.
            self._next_end = self._first_end + math.ceil(
                self._frame_number * self.sample_rate / (self._fps * self.decimation)
            )
        keep_from = max(self._buffer_start, self._next_end - self.window_samples + 1)
        self._buffer = self._buffer[keep_from - self._buffer_start :]
        self._buffer_start = keep_from
        return results

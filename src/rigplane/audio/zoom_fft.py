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


@dataclass(frozen=True)
class ZoomSpectrum:
    frequencies_hz: npt.NDArray[np.float64]
    db: npt.NDArray[np.float64]
    true_bin_count: int
    time_s: float
    first_valid_time_s: float
    inband_db: npt.NDArray[np.float64]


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
        self.sample_rate = sample_rate
        self._low, self._high = analysis_low_hz, analysis_high_hz
        self._usable_low, self._usable_high = usable_low_hz, usable_high_hz
        self._center = (self._low + self._high) / 2
        width = self._high - self._low
        self.decimation = max(1, math.floor(sample_rate / (3 * width)))
        rate = sample_rate / self.decimation
        # 85 ms minimum and 256 in-band intervals for wide bands; cap at
        # 265 ms so narrow CW settles in about 300 ms including FIR history.
        aperture = min(
            0.265, max(0.0853333333333, 256 / (usable_high_hz - usable_low_hz))
        )
        self.window_samples = max(2, round(rate * aperture))
        self._window = np.hanning(self.window_samples)
        # Padding smooths the display, not the independent resolution.
        self._fft_size = 1 << (16 * self.window_samples - 1).bit_length()
        if self.decimation > 1:
            # Kaiser ~60 dB; stop edge protects the retained band from aliases.
            transition = rate - width
            count = max(
                7, math.ceil(20.2 * sample_rate / (2 * math.pi * transition)) + 1
            )
            count += 1 - count % 2
            positions = np.arange(count) - (count - 1) / 2
            cutoff = rate / (2 * sample_rate)
            taps = 2 * cutoff * np.sinc(2 * cutoff * positions) * np.kaiser(count, 5.0)
            taps /= taps.sum()
        else:
            taps = np.ones(1)
        self._taps = np.asarray(taps[::-1], dtype=np.complex64)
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
        self._true_mask = (true_freq >= usable_low_hz) & (true_freq <= usable_high_hz)
        self.reset()

    def reset(self) -> None:
        """Discard mixer, filter, window and cadence history."""
        self._tail = np.zeros(self._taps.size - 1, dtype=np.complex64)
        self._next_output = 0
        self._input_count = 0
        self._buffer = np.empty(0, dtype=np.complex64)
        self._buffer_start = 0
        self._next_end = self._first_end
        self._frame_number = 0

    def feed(self, pcm: npt.NDArray[np.int16]) -> list[ZoomSpectrum]:
        """Consume a PCM chunk and return every due analysis in sample order."""
        if pcm.ndim != 1 or pcm.dtype != np.int16:
            raise ValueError("expected a one-dimensional PCM16 array")
        indices = np.arange(
            self._input_count, self._input_count + pcm.size, dtype=np.float64
        )
        mixed = (
            pcm.astype(np.float64)
            / 32768
            * np.exp(-2j * np.pi * self._center / self.sample_rate * indices)
        ).astype(np.complex64)
        start_input = self._input_count
        self._input_count += pcm.size
        extended = np.concatenate((self._tail, mixed))
        if self._taps.size > 1:
            self._tail = extended[-(self._taps.size - 1) :]
        first = self._next_output
        last_output = (self._input_count - 1) // self.decimation
        if last_output >= first:
            windows = np.lib.stride_tricks.sliding_window_view(
                extended, self._taps.size
            )
            data = (
                windows[
                    first * self.decimation - start_input : last_output
                    * self.decimation
                    - start_input
                    + 1 : self.decimation
                ]
                @ self._taps
            )
            self._next_output = last_output + 1
        else:
            data = np.empty(0, dtype=np.complex64)
        if data.size:
            if not self._buffer.size:
                self._buffer_start = first
            self._buffer = np.concatenate((self._buffer, data))
        results: list[ZoomSpectrum] = []
        last = self._buffer_start + self._buffer.size - 1
        while self._next_end <= last:
            start = self._next_end - self.window_samples + 1 - self._buffer_start
            segment = self._buffer[start : start + self.window_samples]
            spectrum = np.fft.fftshift(
                np.fft.fft(segment * self._window, n=self._fft_size)
            )
            magnitude = np.abs(spectrum[self._mask]) / self._window.sum()
            with np.errstate(divide="ignore"):
                db = 20 * np.log10(magnitude)
                true_magnitude = np.abs(
                    np.fft.fftshift(np.fft.fft(segment * self._window))[self._true_mask]
                ) / self._window.sum()
                inband_db = 20 * np.log10(np.maximum(true_magnitude, 1e-14))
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
            # Schedule at 20 Hz in input time, avoiding cumulative rounding drift.
            self._next_end = self._first_end + math.ceil(
                self._frame_number * self.sample_rate / (20 * self.decimation)
            )
        keep_from = max(self._buffer_start, self._next_end - self.window_samples + 1)
        self._buffer = self._buffer[keep_from - self._buffer_start :]
        self._buffer_start = keep_from
        return results

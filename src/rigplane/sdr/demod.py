"""Streaming receive-only IQ demodulation with 48 kHz, 20 ms float frames."""

from __future__ import annotations

import math
import time
from typing import Literal, cast

import numpy as np

from rigplane.sdr.iq_scope import _DecimStage, _kaiser_lowpass, _translate
from rigplane.sdr.types import IqBlock

Mode = Literal["USB", "LSB", "CW", "AM", "NFM"]
AUDIO_RATE = 48_000
FRAME_SAMPLES = 960


class Demodulator:
    """Convert contiguous IQ blocks into 20 ms mono float audio frames.

    The offset is relative to the capture centre, positive towards higher RF.
    Bandwidth is the full complex channel width for AM/FM and the upper audio
    frequency for SSB/CW. The first frame includes filter startup transients.
    """

    def __init__(
        self,
        sample_rate_hz: int,
        center_freq_hz: int,
        offset_hz: float,
        mode: Mode,
        bandwidth_hz: float,
        *,
        agc: bool = True,
    ) -> None:
        if mode not in ("USB", "LSB", "CW", "AM", "NFM"):
            raise ValueError("unsupported mode")
        if sample_rate_hz < AUDIO_RATE or not math.isfinite(offset_hz):
            raise ValueError("invalid sample rate or offset")
        if not math.isfinite(bandwidth_hz) or not 400 <= bandwidth_hz <= 18_000:
            raise ValueError("bandwidth must be between 400 and 18000 Hz")
        width = bandwidth_hz if mode in ("USB", "LSB", "CW") else bandwidth_hz / 2
        if abs(offset_hz) + width >= sample_rate_hz / 2:
            raise ValueError("channel extends beyond capture")
        self.sample_rate_hz = sample_rate_hz
        self.center_freq_hz = center_freq_hz
        self.mode = mode
        self.bandwidth_hz = bandwidth_hz
        self.agc = agc
        self.cpu_seconds: dict[str, float] = dict.fromkeys(
            ("frontend", "resample", "channel", "demod", "agc"), 0.0
        )
        self.input_samples = 0
        factor = max(1, sample_rate_hz // 96_000)
        self._rate = sample_rate_hz / factor
        stop = min(self._rate / 2 * 0.98, AUDIO_RATE / 2 * 0.98)
        passed = min(width * 1.05, stop * 0.8)
        taps = _kaiser_lowpass(np, sample_rate_hz, passed, stop)
        self._front = _DecimStage(
            np, _translate(np, taps, 2 * math.pi * offset_hz / sample_rate_hz), factor
        )
        self._rotation = -2 * math.pi * offset_hz * factor / sample_rate_hz
        self._resample_step = self._rate / AUDIO_RATE
        self._resample_pos = 0.0
        self._resample_count = 0
        self._last: complex | None = None
        if mode in ("USB", "LSB", "CW"):
            low = min(200.0, bandwidth_hz / 4)
            mid = (bandwidth_hz + low) / 2
            half = (bandwidth_hz - low) / 2
            taps = _kaiser_lowpass(np, AUDIO_RATE, half * 0.90, half * 1.10)
            sign = -1 if mode == "LSB" else 1
            taps = _translate(np, taps, sign * 2 * math.pi * mid / AUDIO_RATE)
        else:
            edge = bandwidth_hz / 2
            taps = _kaiser_lowpass(np, AUDIO_RATE, edge * 0.85, edge * 1.15)
        self._channel = _DecimStage(np, taps, 1)
        self._iq_pending: np.ndarray = np.empty(0, dtype=np.complex64)
        self._previous: complex = 0j
        self._dc = 0.0
        self._gain = 1.0

    def _resample(self, samples: np.ndarray) -> np.ndarray:
        if not samples.size:
            return samples
        start = self._resample_count
        self._resample_count += samples.size
        if self._last is None:
            self._last = complex(samples[0])
        data = np.concatenate((np.asarray([self._last], dtype=np.complex64), samples))
        self._last = complex(samples[-1])
        # An exactly aligned final sample does not require a future neighbour.
        remaining = self._resample_count - 1 - self._resample_pos
        count = max(0, math.floor(remaining / self._resample_step + 1e-12) + 1)
        pos = self._resample_pos + np.arange(count) * self._resample_step
        self._resample_pos += count * self._resample_step
        index = np.floor(pos).astype(np.int64)
        fraction = pos - index
        local = index - start + 1
        return cast(
            np.ndarray,
            np.asarray(
                data[local] * (1 - fraction)
                + data[np.minimum(local + 1, len(data) - 1)] * fraction,
                dtype=np.complex64,
            ),
        )

    def process(self, block: IqBlock) -> list[np.ndarray]:
        if (
            block.sample_rate_hz != self.sample_rate_hz
            or block.center_freq_hz != self.center_freq_hz
        ):
            raise ValueError("IQ block rate or centre changed")
        if block.overflow:
            raise ValueError("IQ discontinuity: create a new demodulator")
        if block.samples.ndim != 1 or block.samples.dtype != np.complex64:
            raise ValueError("IQ samples must be one-dimensional complex64")
        self.input_samples += block.samples.size
        start = time.process_time()
        mixed, first = self._front.process(block.samples)
        mixed = mixed * np.exp(1j * self._rotation * np.arange(first, first + mixed.size))
        self.cpu_seconds["frontend"] += time.process_time() - start
        start = time.process_time()
        resampled = self._resample(np.asarray(mixed, dtype=np.complex64))
        self.cpu_seconds["resample"] += time.process_time() - start
        start = time.process_time()
        filtered, _ = self._channel.process(resampled)
        self.cpu_seconds["channel"] += time.process_time() - start
        self._iq_pending = np.concatenate((self._iq_pending, filtered))
        frames: list[np.ndarray] = []
        while self._iq_pending.size >= FRAME_SAMPLES:
            iq = self._iq_pending[:FRAME_SAMPLES]
            self._iq_pending = self._iq_pending[FRAME_SAMPLES:]
            start = time.process_time()
            audio: np.ndarray
            if self.mode in ("USB", "LSB", "CW"):
                audio = iq.real.astype(np.float64)
            elif self.mode == "AM":
                envelope = np.abs(iq).astype(np.float64)
                # The slow DC estimate is updated once per 20 ms frame.
                self._dc += 0.2 * (float(np.mean(envelope)) - self._dc)
                audio = envelope - self._dc
            else:
                prev = np.concatenate((np.asarray([self._previous]), iq[:-1]))
                audio = np.angle(iq * np.conj(prev)) * (AUDIO_RATE / (2 * math.pi * 3000))
                self._previous = complex(iq[-1])
            self.cpu_seconds["demod"] += time.process_time() - start
            start = time.process_time()
            if self.agc:
                rms = float(np.sqrt(np.mean(audio * audio)))
                target = min(10_000.0, 0.15 / max(rms, 1e-12))
                self._gain = (
                    target if target < self._gain else self._gain + 0.33 * (target - self._gain)
                )
                audio = audio * self._gain
            frames.append(np.asarray(np.clip(audio, -1, 1), dtype=np.float32))
            self.cpu_seconds["agc"] += time.process_time() - start
        return frames

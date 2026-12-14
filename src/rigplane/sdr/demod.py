"""Streaming receive-only IQ demodulation with 48 kHz, 20 ms float frames."""

from __future__ import annotations

import math
import time
from typing import Literal, cast

import numpy as np

from rigplane.sdr.demod_core import DemodCore
from rigplane.sdr.iq_scope import _DecimStage, _kaiser_lowpass, _translate
from rigplane.sdr.types import IqBlock

Mode = Literal["USB", "LSB", "CW", "AM", "NFM"]
AUDIO_RATE = 48_000
FRAME_SAMPLES = 960


class Demodulator:
    """Convert contiguous IQ blocks into 20 ms mono float audio frames.

    The offset is relative to the capture centre, positive towards higher RF.
    Bandwidth is the full complex channel width for AM/FM and the upper audio
    frequency for SSB. CW selects the upper sideband from 0 to bandwidth Hz,
    then shifts it up by cw_tone_hz (700 Hz by default). The first frame
    includes filter startup transients.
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
        cw_tone_hz: float = 700.0,
    ) -> None:
        if mode not in ("USB", "LSB", "CW", "AM", "NFM"):
            raise ValueError("unsupported mode")
        if sample_rate_hz < AUDIO_RATE or not math.isfinite(offset_hz):
            raise ValueError("invalid sample rate or offset")
        if not math.isfinite(bandwidth_hz) or not 400 <= bandwidth_hz <= 18_000:
            raise ValueError("bandwidth must be between 400 and 18000 Hz")
        if not math.isfinite(cw_tone_hz) or not 0 < cw_tone_hz < AUDIO_RATE / 2:
            raise ValueError("invalid CW tone")
        if mode == "CW" and cw_tone_hz + bandwidth_hz >= AUDIO_RATE / 2:
            raise ValueError("CW passband exceeds audio Nyquist")
        width = bandwidth_hz if mode in ("USB", "LSB", "CW") else bandwidth_hz / 2
        if abs(offset_hz) + width >= sample_rate_hz / 2:
            raise ValueError("channel extends beyond capture")
        self.sample_rate_hz = sample_rate_hz
        self.center_freq_hz = center_freq_hz
        self.mode = mode
        self.bandwidth_hz = bandwidth_hz
        self.agc = agc
        self.cw_tone_hz = cw_tone_hz
        self.cpu_seconds: dict[str, float] = {"core": 0.0, "modes": 0.0}
        self.input_samples = 0
        self._core = DemodCore(sample_rate_hz, offset_hz, width)
        self._rate = self._core.output_rate_hz
        self._resample_step = self._rate / AUDIO_RATE
        self._resample_pos = 0.0
        self._resample_count = 0
        self._last: complex | None = None
        if mode in ("USB", "LSB", "CW"):
            low = 0.0 if mode == "CW" else min(200.0, bandwidth_hz / 4)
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
        self._cw_samples = 0
        self._finished = False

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
        if self._finished:
            raise ValueError("demodulator has been flushed")
        self.input_samples += block.samples.size
        start = time.process_time()
        baseband = self._core.process(block.samples)
        self.cpu_seconds["core"] += time.process_time() - start
        start = time.process_time()
        resampled = self._resample(baseband)
        filtered, _ = self._channel.process(resampled)
        self._iq_pending = np.concatenate((self._iq_pending, filtered))
        frames = self._frames()
        self.cpu_seconds["modes"] += time.process_time() - start
        return frames

    def flush(self) -> list[np.ndarray]:
        """Emit the last partial audio frame, padded with zeros; finish the stream."""
        if self._finished:
            return []
        self._finished = True
        if not self._iq_pending.size:
            return []
        start = time.process_time()
        frames = self._frames(partial=True)
        self.cpu_seconds["modes"] += time.process_time() - start
        return frames

    def _frames(self, *, partial: bool = False) -> list[np.ndarray]:
        frames: list[np.ndarray] = []
        while self._iq_pending.size >= FRAME_SAMPLES or (
            partial and self._iq_pending.size
        ):
            iq = self._iq_pending[:FRAME_SAMPLES]
            self._iq_pending = self._iq_pending[FRAME_SAMPLES:]
            audio: np.ndarray
            if self.mode == "CW":
                indices = self._cw_samples + np.arange(iq.size)
                audio = (
                    iq * np.exp(2j * np.pi * self.cw_tone_hz * indices / AUDIO_RATE)
                ).real
                self._cw_samples += iq.size
            elif self.mode in ("USB", "LSB"):
                audio = iq.real.astype(np.float64)
            elif self.mode == "AM":
                envelope = np.abs(iq).astype(np.float64)
                # The slow DC estimate is updated once per 20 ms frame.
                self._dc += 0.2 * (float(np.mean(envelope)) - self._dc)
                audio = envelope - self._dc
            else:
                prev = np.concatenate((np.asarray([self._previous]), iq[:-1]))
                audio = np.angle(iq * np.conj(prev)) * (
                    AUDIO_RATE / (2 * math.pi * 3000)
                )
                self._previous = complex(iq[-1])
            if self.agc:
                rms = float(np.sqrt(np.mean(audio * audio)))
                target = min(10_000.0, 0.15 / max(rms, 1e-12))
                self._gain = (
                    target
                    if target < self._gain
                    else self._gain + 0.33 * (target - self._gain)
                )
                audio = audio * self._gain
            audio = np.pad(audio, (0, FRAME_SAMPLES - audio.size))
            frames.append(np.asarray(np.clip(audio, -1, 1), dtype=np.float32))
        return frames

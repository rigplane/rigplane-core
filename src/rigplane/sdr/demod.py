"""Streaming receive-only IQ demodulation with 48 kHz, 20 ms float frames."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

import numpy as np

from rigplane.sdr.decimator import DecimStage, kaiser_lowpass, translate_taps
from rigplane.sdr.demod_core import DemodCore
from rigplane.sdr.types import IqBlock

if TYPE_CHECKING:
    from rigplane.sdr.decimator import Taps

Mode = Literal["USB", "LSB", "CW", "AM", "NFM", "WFM"]
AUDIO_RATE = 48_000
FRAME_SAMPLES = 960


class StageSeconds(TypedDict):
    core: float
    modes: float


@dataclass(frozen=True)
class ModeSpec:
    channel_bandwidth_hz: float
    max_bandwidth_hz: float
    detector: Literal["product", "cw", "envelope", "quadrature"]
    audio_rate_hz: int = AUDIO_RATE
    deemphasis_us: float = 0.0
    sideband: int = 0
    deviation_hz: float = 1.0
    audio_passband_hz: float = 0.0
    audio_stopband_hz: float = 0.0


MODES: dict[str, ModeSpec] = {
    "USB": ModeSpec(3000, 18_000, "product", sideband=1),
    "LSB": ModeSpec(3000, 18_000, "product", sideband=-1),
    "CW": ModeSpec(1200, 18_000, "cw", sideband=1),
    "AM": ModeSpec(8000, 18_000, "envelope"),
    "NFM": ModeSpec(
        12_500,
        25_000,
        "quadrature",
        deviation_hz=5000,
        audio_passband_hz=3000,
        audio_stopband_hz=5000,
    ),
    "WFM": ModeSpec(
        200_000,
        250_000,
        "quadrature",
        deemphasis_us=75.0,
        deviation_hz=75_000,
        audio_passband_hz=15_000,
        audio_stopband_hz=18_000,
    ),
}


class Demodulator:
    """Convert contiguous IQ blocks into 20 ms mono float audio frames.

    The offset is relative to the capture centre, positive towards higher RF.
    Bandwidth is the full complex channel width for AM/FM and the upper audio
    frequency for SSB. CW selects the upper sideband from 0 to bandwidth Hz,
    then shifts it up by cw_tone_hz (700 Hz by default). The first frame
    includes filter startup transients. De-emphasis defaults to 75 us for WFM
    and off for other modes; deemphasis_us=0 explicitly disables it.
    """

    def __init__(
        self,
        sample_rate_hz: int,
        center_freq_hz: int,
        offset_hz: float,
        mode: Mode,
        bandwidth_hz: float | None = None,
        *,
        agc: bool = True,
        cw_tone_hz: float = 700.0,
        deemphasis_us: float | None = None,
    ) -> None:
        if mode not in MODES:
            raise ValueError("unsupported mode")
        spec = MODES[mode]
        if bandwidth_hz is None:
            bandwidth_hz = spec.channel_bandwidth_hz
        if sample_rate_hz < AUDIO_RATE or not math.isfinite(offset_hz):
            raise ValueError("invalid sample rate or offset")
        if (
            not math.isfinite(bandwidth_hz)
            or not 400 <= bandwidth_hz <= spec.max_bandwidth_hz
        ):
            raise ValueError(
                f"bandwidth must be between 400 and {spec.max_bandwidth_hz:g} Hz"
            )
        deemphasis_us = spec.deemphasis_us if deemphasis_us is None else deemphasis_us
        if not math.isfinite(deemphasis_us) or deemphasis_us < 0:
            raise ValueError("de-emphasis must be finite and nonnegative")
        if not math.isfinite(cw_tone_hz) or not 0 < cw_tone_hz < AUDIO_RATE / 2:
            raise ValueError("invalid CW tone")
        if spec.detector == "cw" and cw_tone_hz + bandwidth_hz >= AUDIO_RATE / 2:
            raise ValueError("CW passband exceeds audio Nyquist")
        width = bandwidth_hz if spec.sideband else bandwidth_hz / 2
        if abs(offset_hz) + width >= sample_rate_hz / 2:
            raise ValueError("channel extends beyond capture")
        self.sample_rate_hz = sample_rate_hz
        self.center_freq_hz = center_freq_hz
        self.mode = mode
        self._spec = spec
        self.audio_rate_hz = spec.audio_rate_hz
        self.bandwidth_hz = bandwidth_hz
        self.agc = agc
        self.cw_tone_hz = cw_tone_hz
        self.cpu_seconds: StageSeconds = {"core": 0.0, "modes": 0.0}
        self.input_samples = 0
        self._core = DemodCore(sample_rate_hz, offset_hz, width)
        self._rate = self._core.output_rate_hz
        self._resample_step = self._rate / self.audio_rate_hz
        self._resample_pos = 0.0
        self._resample_count = 0
        self._last: complex | None = None
        taps: Taps
        if spec.sideband:
            low = 0.0 if spec.detector == "cw" else min(200.0, bandwidth_hz / 4)
            mid = (bandwidth_hz + low) / 2
            half = (bandwidth_hz - low) / 2
            taps = kaiser_lowpass(np, self._rate, half * 0.90, half * 1.10)
            taps = translate_taps(
                np, taps, spec.sideband * 2 * math.pi * mid / self._rate
            )
        else:
            edge = bandwidth_hz / 2
            taps = kaiser_lowpass(
                np, self._rate, edge * 0.85, min(edge * 1.15, self._rate * 0.49)
            )
        self._channel = DecimStage(np, taps, 1)
        tail_samples = int(taps.size) - 1
        self._audio_filter: DecimStage | None = None
        if spec.audio_passband_hz:
            audio_taps = kaiser_lowpass(
                np, self._rate, spec.audio_passband_hz, spec.audio_stopband_hz
            )
            self._audio_filter = DecimStage(np, audio_taps, 1)
            tail_samples += int(audio_taps.size) - 1
        self._drain_input_samples = (
            self._core.tail_input_samples
            + (tail_samples + math.ceil(self._resample_step)) * self._core.factor
        )
        self._deemphasis_alpha = (
            math.exp(-1 / (self.audio_rate_hz * deemphasis_us * 1e-6))
            if deemphasis_us
            else 0.0
        )
        self._deemphasis_state = 0.0
        self._audio_pending: np.ndarray = np.empty(0, dtype=np.float64)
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
        return self._process_samples(block.samples)

    def _process_samples(self, samples: np.ndarray) -> list[np.ndarray]:
        start = time.process_time()
        baseband = self._core.process(samples)
        self.cpu_seconds["core"] += time.process_time() - start
        start = time.process_time()
        filtered, _ = self._channel.process(baseband)
        detected = self._detect(filtered)
        resampled = self._resample(detected).real
        self._audio_pending = np.concatenate((self._audio_pending, resampled))
        frames = self._frames()
        self.cpu_seconds["modes"] += time.process_time() - start
        return frames

    def flush(self) -> list[np.ndarray]:
        """Drain the FIR pipeline and pad the final frame; finish the stream."""
        if self._finished:
            return []
        self._finished = True
        if not self.input_samples:
            return []
        frames = self._process_samples(
            np.zeros(self._drain_input_samples, dtype=np.complex64)
        )
        start = time.process_time()
        frames.extend(self._frames(partial=True))
        self.cpu_seconds["modes"] += time.process_time() - start
        return frames

    def _detect(self, iq: np.ndarray) -> np.ndarray:
        if not iq.size:
            return np.empty(0, dtype=np.float64)
        detector = self._spec.detector
        if detector == "cw":
            indices: np.ndarray[Any, np.dtype[np.intp]] = self._cw_samples + np.arange(
                iq.size
            )
            self._cw_samples += iq.size
            audio: np.ndarray[Any, np.dtype[np.float64]] = (
                iq * np.exp(2j * np.pi * self.cw_tone_hz * indices / self._rate)
            ).real
            return audio
        if detector == "product":
            return iq.real
        if detector == "envelope":
            envelope: np.ndarray[Any, np.dtype[np.float32]] = np.abs(iq)
            return envelope
        previous = np.concatenate((np.asarray([self._previous]), iq[:-1]))
        multiplex = np.angle(iq * np.conj(previous)) * (
            self._rate / (2 * math.pi * self._spec.deviation_hz)
        )
        self._previous = complex(iq[-1])
        return self._decode_fm_mono(multiplex)

    def _decode_fm_mono(self, multiplex: np.ndarray) -> np.ndarray:
        """Mono extraction; extension point for later WFM pilot/stereo decoding."""
        assert self._audio_filter is not None
        audio, _ = self._audio_filter.process(multiplex)
        mono: np.ndarray[Any, np.dtype[np.floating[Any]]] = audio.real
        return mono

    def _frames(self, *, partial: bool = False) -> list[np.ndarray]:
        frames: list[np.ndarray] = []
        while self._audio_pending.size >= FRAME_SAMPLES or (
            partial and self._audio_pending.size
        ):
            audio: np.ndarray[Any, np.dtype[np.float64]] = self._audio_pending[
                :FRAME_SAMPLES
            ].astype(np.float64)
            self._audio_pending = self._audio_pending[FRAME_SAMPLES:]
            if self._spec.detector == "envelope":
                # The slow DC estimate is updated once per 20 ms frame.
                self._dc += 0.2 * (float(np.mean(audio)) - self._dc)
                audio -= self._dc
            if self._deemphasis_alpha:
                alpha = self._deemphasis_alpha
                for i in range(audio.size):
                    self._deemphasis_state = (1 - alpha) * audio[
                        i
                    ] + alpha * self._deemphasis_state
                    audio[i] = self._deemphasis_state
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

"""Offline CF32 receiver: python -m rigplane.sdr.demod_tool --help."""

from __future__ import annotations

import argparse
import json
import math
import os
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast

import numpy as np

from rigplane.sdr.demod import AUDIO_RATE, MODES, Demodulator, StageSeconds
from rigplane.sdr.types import IqBlock


def _fields(value: object, names: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != names:
        raise ValueError(f"expected metrics fields: {sorted(names)}")
    return cast(dict[str, object], value)


def _seconds(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("metrics seconds must be numbers")
    if not math.isfinite(value) or value < 0:
        raise ValueError("metrics seconds must be finite and nonnegative")
    return float(value)


@dataclass(frozen=True)
class StageTiming:
    core: float
    modes: float

    @classmethod
    def from_stage_seconds(cls, value: StageSeconds) -> StageTiming:
        return cls(**value)

    @classmethod
    def from_dict(cls, value: object) -> StageTiming:
        fields = _fields(value, {"core", "modes"})
        return cls(_seconds(fields["core"]), _seconds(fields["modes"]))


@dataclass(frozen=True)
class DemodMetrics:
    signal_seconds: float
    cpu_seconds: StageTiming
    cpu_seconds_per_signal_second: StageTiming

    def to_json(self) -> str:
        return json.dumps(asdict(self), allow_nan=False)

    @classmethod
    def from_json(cls, value: str) -> DemodMetrics:
        fields = _fields(
            json.loads(value),
            {"signal_seconds", "cpu_seconds", "cpu_seconds_per_signal_second"},
        )
        return cls(
            _seconds(fields["signal_seconds"]),
            StageTiming.from_dict(fields["cpu_seconds"]),
            StageTiming.from_dict(fields["cpu_seconds_per_signal_second"]),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="raw little-endian complex float32 IQ")
    parser.add_argument("output", type=Path, help="mono 16-bit WAV")
    parser.add_argument(
        "--sample-rate", type=int, required=True, help="IQ samples per second"
    )
    parser.add_argument(
        "--center", type=int, required=True, help="capture centre in Hz"
    )
    parser.add_argument(
        "--offset", type=float, required=True, help="tuning offset in Hz"
    )
    parser.add_argument("--mode", choices=tuple(MODES), required=True)
    parser.add_argument(
        "--bandwidth", type=float, required=True, help="bandwidth in Hz"
    )
    parser.add_argument("--cw-tone", type=float, default=700.0, help="CW tone in Hz")
    parser.add_argument(
        "--deemphasis-us",
        type=float,
        help="de-emphasis in microseconds (0 disables; mode default if omitted)",
    )
    parser.add_argument("--max-seconds", type=float)
    args = parser.parse_args()
    if args.max_seconds is not None and (
        not math.isfinite(args.max_seconds) or args.max_seconds <= 0
    ):
        parser.error("--max-seconds must be positive and finite")
    if args.input.resolve() == args.output.resolve() or (
        args.output.exists() and os.path.samefile(args.input, args.output)
    ):
        parser.error("input and output must be different files")
    demod = Demodulator(
        args.sample_rate,
        args.center,
        args.offset,
        args.mode,
        args.bandwidth,
        cw_tone_hz=args.cw_tone,
        deemphasis_us=args.deemphasis_us,
    )
    limit = (
        None if args.max_seconds is None else int(args.sample_rate * args.max_seconds)
    )
    with args.input.open("rb") as source, wave.open(str(args.output), "wb") as output:
        output.setparams((1, 2, AUDIO_RATE, 0, "NONE", "not compressed"))
        while limit is None or demod.input_samples < limit:
            count = max(1, args.sample_rate // 50)
            if limit is not None:
                count = min(count, limit - demod.input_samples)
            data = source.read(count * 8)
            if len(data) % 8:
                raise ValueError("IQ file ends with a partial complex sample")
            if not data:
                break
            samples = np.frombuffer(data, dtype="<c8").astype(np.complex64, copy=False)
            block = IqBlock(
                samples,
                args.center,
                args.sample_rate,
                demod.input_samples / args.sample_rate,
            )
            for frame in demod.process(block):
                output.writeframesraw((frame * 32767).astype("<i2").tobytes())
        for frame in demod.flush():
            output.writeframesraw((frame * 32767).astype("<i2").tobytes())
    seconds = demod.input_samples / args.sample_rate
    timing = StageTiming.from_stage_seconds(demod.cpu_seconds)
    print(
        DemodMetrics(
            seconds,
            timing,
            StageTiming(
                timing.core / seconds if seconds else 0.0,
                timing.modes / seconds if seconds else 0.0,
            ),
        ).to_json()
    )


if __name__ == "__main__":
    main()

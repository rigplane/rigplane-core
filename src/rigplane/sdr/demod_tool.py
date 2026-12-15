"""Offline CF32 receiver: python -m rigplane.sdr.demod_tool --help."""

from __future__ import annotations

import argparse
import json
import math
import wave
from pathlib import Path

import numpy as np

from rigplane.sdr.demod import AUDIO_RATE, MODES, Demodulator
from rigplane.sdr.types import IqBlock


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
    parser.add_argument(
        "--mode", choices=tuple(MODES), required=True
    )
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
    if args.input.resolve() == args.output.resolve():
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
    print(
        json.dumps(
            {
                "signal_seconds": seconds,
                "cpu_seconds": demod.cpu_seconds,
                "cpu_seconds_per_signal_second": {
                    name: value / seconds if seconds else 0.0
                    for name, value in demod.cpu_seconds.items()
                },
            }
        )
    )


if __name__ == "__main__":
    main()

"""Generate capture fixtures: python scripts/bench/audio_capture_pcm.py OUTPUT_DIR."""

import argparse
import math
import random
import struct
from pathlib import Path

RATE = 48_000
CASES = ("usb-2700", "lsb-2700", "cw-500", "cw-100", "cw-50",
         "cw-500-pbt-shifted", "usb-2700-notch", "usb-2700-contour")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for case in CASES:
        rng = random.Random(5985)
        tones = ((612, 0.16), (642, 0.08)) if case.startswith("cw-") else (
            (400, 0.12), (1200, 0.12), (2400, 0.12))
        samples = []
        for n in range(RATE):
            sample = rng.gauss(0, 0.01) + sum(
                amplitude * math.sin(2 * math.pi * freq * n / RATE)
                for freq, amplitude in tones
            )
            samples.append(round(max(-1, min(1, sample)) * 32767))
        (args.output_dir / f"{case}.pcm").write_bytes(struct.pack(f"<{RATE}h", *samples))


if __name__ == "__main__":
    main()

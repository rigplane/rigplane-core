"""Capture real server scope frames for the product audio renderer.

Deterministic seeded PCM (20 ms chunks, 48 kHz) is fed through the real
``AudioFftSource`` + ``ScopeHub`` follow subscription (width 800, as the
browser asks). Per case the last pixel-bearing frame is written as the
real v2 wire bytes (``encode_scope_frame_v2``, level-scale and audio-axis
extensions included via the ``ext`` feature, as the scope handler sends)
to ``<case>.bin`` plus a ``<case>.json`` receipt.

Runs unchanged on the old base and on the new server branch: optional
source facts (``usable_audio_hz``, zoom true-bin count) are feature-detected.

    python scripts/bench/audio_capture_frames.py --output DIR [--case cw-50]
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from rigplane.audio import fft_scope
from rigplane.audio.scope_source import AudioFftSource, AudioPassband
from rigplane.scope.hub import ScopeHub
from rigplane.scope.models import FollowView, Subscription
from rigplane.web.protocol import encode_scope_frame_v2

RATE = 48000
CHUNK = RATE // 50  # 20 ms
DIAL = 14_100_000
WIDTH = 800
SEED = 5985
CASES = ("usb-2700", "lsb-2700", "cw-500", "cw-100", "cw-50")


class PcmInput:
    async def acquire(self, callback):
        self.callback = callback

    async def release(self):
        self.callback = None


def _pcm(name: str, seconds: int = 8) -> np.ndarray:
    rng = np.random.default_rng(SEED)
    count = RATE * seconds
    t = np.arange(count) / RATE
    noise = rng.normal(0, 32768 * 10 ** (-40 / 20), count)  # white noise -40 dBFS
    if name.startswith("cw-"):
        tones = ((612, 0.10), (642, 0.05))
    else:
        tones = ((400, 0.10), (1200, 0.10), (2400, 0.10))
    signal = noise + sum(
        amp * 32768 * np.sin(2 * np.pi * freq * t) for freq, amp in tones
    )
    return np.clip(signal, -32768, 32767).astype("<i2")


def _facts(name: str) -> tuple[AudioPassband, float]:
    """AudioPassband facts and the follow span the browser asks for."""
    if name.startswith("cw-"):
        width = int(name[3:])
        margin = width / 8
        extra = {}
        if "usable_audio_hz" in AudioPassband.__dataclass_fields__:
            extra = {"usable_audio_hz": (600 - width / 2, 600 + width / 2)}
        facts = AudioPassband(
            DIAL, -width / 2 - margin, width / 2 + margin, "upper", -600, **extra
        )
        return facts, width * 1.25
    lower = name.startswith("lsb")
    facts = AudioPassband(
        DIAL, -24000 if lower else 0, 0 if lower else 24000,
        "lower" if lower else "upper", 0,
    )
    return facts, 24000.0


async def capture(name: str, output: Path) -> dict:
    facts, span = _facts(name)
    tap = PcmInput()
    source = AudioFftSource(tap, lambda: facts)
    wire: list = []
    hub = ScopeHub(encoder=lambda frame: wire.append(frame) or b"frame")
    hub.register("audio_fft", source)
    sub = await hub.subscribe(
        Subscription("audio_fft", None, FollowView("vfo", span), WIDTH, 20,
                     features=("ext",))
    )
    initial_grant = asdict(sub.granted)
    pcm = _pcm(name)
    first_ms = None
    fed = 0
    # The producer rate-limits on a wall clock; drive it with the simulated
    # PCM clock so a fast feed still yields the real frame cadence. The new
    # server branch may not expose this module clock — then feed as-is.
    clock = SimpleNamespace(now=1.0)
    old_time = getattr(fft_scope, "time", None)
    if old_time is not None:
        fft_scope.time = SimpleNamespace(monotonic=lambda: clock.now)
    try:
        for start in range(0, len(pcm), CHUNK):
            clock.now = 1 + (start + CHUNK) / RATE
            tap.callback(pcm[start:start + CHUNK].tobytes())
            fed = start + CHUNK
            await asyncio.sleep(0)
            if first_ms is None and any(f.pixels for f in wire):
                first_ms = fed * 1000 / RATE
            if sum(f.pixels is not None for f in wire) >= 60:
                break
        frames = [f for f in wire if f.pixels is not None]
        if not frames:
            raise RuntimeError(f"{name}: no pixel-bearing frames")
        last = frames[-1]
        (output / f"{name}.bin").write_bytes(encode_scope_frame_v2(last))
        pixels = np.frombuffer(last.pixels, dtype=np.uint8).astype(float)
        peak = int(np.argmax(pixels))
        span_hz = last.view_end_hz - last.view_start_hz
        peak_hz = last.view_start_hz + (peak + 0.5) * span_hz / len(pixels)
        carrier = last.audio_axis.carrier_hz if last.audio_axis else None
        zoom = getattr(source, "_zoom", None) or getattr(source, "producer", None)
        receipt = {
            "case": name,
            "pcm_seed": SEED,
            "sample_rate_hz": RATE,
            "chunk_ms": 20,
            "grant": asdict(sub.granted),
            "initial_grant": initial_grant,
            "view": [last.view_start_hz, last.view_end_hz],
            "coverage": [last.coverage_start_hz, last.coverage_end_hz],
            "width": last.width,
            "peak_hz": peak_hz,
            "peak_audio_hz": (peak_hz - carrier) * (-1 if last.audio_axis and last.audio_axis.lower else 1) if carrier is not None else None,
            "true_bin_count": getattr(zoom, "true_bin_count", None),
            "frames": len(frames),
            "frames_per_s": len(frames) / (fed / RATE) if fed else None,
            "first_frame_ms": first_ms,
            "levels": asdict(last.levels) if last.levels else None,
            "audio_axis": asdict(last.audio_axis) if last.audio_axis else None,
        }
        (output / f"{name}.json").write_text(json.dumps(receipt, indent=2) + "\n")
        return receipt
    finally:
        if old_time is not None:
            fft_scope.time = old_time
        await sub.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for name in args.case or CASES:
        receipt = asyncio.run(capture(name, args.output))
        print(f"{name}: frames={receipt['frames']} width={receipt['width']} "
              f"peak_hz={receipt['peak_hz']:.1f} peak_audio_hz={receipt['peak_audio_hz']} "
              f"true_bin_count={receipt['true_bin_count']} first_frame_ms={receipt['first_frame_ms']}")


if __name__ == "__main__":
    main()

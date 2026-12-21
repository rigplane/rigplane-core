"""Capture comparable audio FFT images and receipts without a radio.

Run from each checkout (copy this script to the old checkout if needed)::

    uv run --extra scope python scripts/bench/audio_zoom_captures.py --output /tmp/audio-captures

Use --case cw-50 to capture only one case. PCM and the simulated input clock
are identical across cases and revisions; first-frame time includes chunk delivery.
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
from rigplane.scope import ScopeFrame
from rigplane.scope.hub import ScopeHub
from rigplane.scope.models import FollowView, Subscription
from rigplane.scope.render import render_scope_image

RATE = 48000
HOP = 960  # 20 ms chunks, the production PCM delivery size
DIAL = 14_100_000
CASES = ("usb-2700", "lsb-2700", "cw-500", "cw-100", "cw-50", "usb-shift")


class PcmInput:
    async def acquire(self, callback):
        self.callback = callback

    async def release(self):
        self.callback = None


async def capture(name: str, output: Path) -> None:
    """Capture 60 source frames projected through the real hub."""
    cw = name.startswith("cw-")
    width = int(name[3:]) if cw else 2700
    lower = name.startswith("lsb")
    shift = 200 if name == "usb-shift" else 0
    if cw:
        margin = width / 8
        args = (DIAL, -width / 2 - margin, width / 2 + margin, "upper", -600)
        extra = {"usable_audio_hz": (600 - width / 2, 600 + width / 2)}
    else:
        args = (
            DIAL,
            -24000 if lower else shift,
            0 if lower else 24000,
            "lower" if lower else "upper",
            shift,
        )
        extra = {}
    if "usable_audio_hz" not in AudioPassband.__dataclass_fields__:
        extra = {}
    facts = AudioPassband(*args, **extra)
    tap = PcmInput()
    source = AudioFftSource(tap, lambda: facts)
    wire = []
    hub = ScopeHub(encoder=lambda frame: wire.append(frame) or b"frame")
    hub.register("audio", source)
    request = Subscription(
        "audio",
        None,
        FollowView("vfo", width * 1.25 if cw else 2700),
        800,
        20,
        features=("ext",),
    )
    sub = await hub.subscribe(request)
    initial_grant = asdict(sub.granted)
    rng = np.random.default_rng(5985)
    count = RATE * 8
    t = np.arange(count) / RATE
    pcm = np.clip(
        3500 * np.sin(2 * np.pi * 610 * t) + rng.normal(0, 450, count), -32768, 32767
    ).astype("<i2")
    clock = SimpleNamespace(now=1.0)
    old_time = fft_scope.time
    fft_scope.time = SimpleNamespace(monotonic=lambda: clock.now)
    first_ms = None
    elapsed_s = 0.0
    try:
        for start in range(0, count, HOP):
            clock.now = 1 + (start + HOP) / RATE
            tap.callback(pcm[start : start + HOP].tobytes())
            await asyncio.sleep(0)
            elapsed_s = (start + HOP) / RATE
            if first_ms is None and any(frame.pixels for frame in wire):
                first_ms = (start + HOP) * 1000 / RATE
            if sum(frame.pixels is not None for frame in wire) >= 60:
                break
        frames = [frame for frame in wire if frame.pixels is not None][:60]
        if len(frames) != 60:
            raise RuntimeError(f"{name}: only {len(frames)} pixel-bearing frames")
        last = frames[-1]
        pixels = np.frombuffer(last.pixels, dtype=np.uint8).astype(float)
        peak = int(np.argmax(pixels))
        peak_hz = last.view_start_hz + (peak + 0.5) * (
            last.view_end_hz - last.view_start_hz
        ) / len(pixels)
        scale = asdict(last.levels) if last.levels else None
        zoom = getattr(source, "_zoom", None)
        receipt = {
            "case": name,
            "pcm_seed": 5985,
            "sample_rate_hz": RATE,
            "frames": len(frames),
            "frames_per_s": len(frames) / elapsed_s if elapsed_s else 0.0,
            "chunk_ms": HOP * 1000 / RATE,
            "initial_grant": initial_grant,
            "final_grant": asdict(sub.granted),
            "view": [last.view_start_hz, last.view_end_hz],
            "coverage": [last.coverage_start_hz, last.coverage_end_hz],
            "scale": scale,
            "peak_hz": peak_hz,
            "contrast_levels": float(pixels[peak] - np.median(pixels)),
            "true_bin_count": getattr(zoom, "true_bin_count", None),
            "first_valid_frame_ms": first_ms,
            "first_analysis_ms": getattr(zoom, "first_valid_time_s", None) * 1000
            if zoom
            else None,
        }
        images = [
            ScopeFrame(0, 0, int(f.view_start_hz), int(f.view_end_hz), f.pixels, False)
            for f in frames
        ]
        render_scope_image(images, output=output / f"{name}.png")
        (output / f"{name}.json").write_text(json.dumps(receipt, indent=2) + "\n")
    finally:
        fft_scope.time = old_time
        await sub.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    output = args.output.resolve()
    repo = Path(__file__).resolve().parents[2]
    if output == repo or repo in output.parents:
        parser.error("output must be outside the repository")
    output.mkdir(parents=True, exist_ok=True)
    for name in args.case or CASES:
        asyncio.run(capture(name, output))


if __name__ == "__main__":
    main()

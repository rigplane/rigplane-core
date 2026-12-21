#!/usr/bin/env python3
"""Core #5384: before/after diagnostic capture of audio FFT scope frames.

DIAGNOSTIC ONLY. This file lives in a throwaway worktree and is never
committed to the product PR. Nothing here draws or invents spectrum data:
every picture is the project's own renderer applied to frames the server
code under test really produced.

``capture`` (run once per label, ``before`` and ``after``):

1. imports ``rigplane`` from the exact source tree given by ``--source``
   (a ``git archive`` of the SHA under test), never an installed copy, and
   records the git blob id of every module it consumed (checked against the
   SHA when ``--verify-repo`` names a checkout that has it);
2. builds the production ``AudioFftSource`` (4096-point FFT, 48 kHz, 20 fps,
   as ``WebServer`` builds it) on a synthetic PCM tap and feeds it
   deterministic synthetic PCM16, one 50 ms hop per frame, through the
   production ``ScopeHub`` with the subscription the browser sends for an
   ``audio_fft`` surface (follow view, 800 columns, 20 fps, feature ``ext``),
   encoded by the production ``encode_scope_frame_v2`` and decoded back to
   prove the saved bytes round-trip;
3. records every wire frame's metrics and the level mapper's estimator bin
   range in ``receipt.json``;
4. renders the captured frames with the project's backend renderer
   (``rigplane.scope.render.render_scope_image``) into one small PNG per
   scenario, captioned with SHA, scenario, geometry and metrics.

``compose`` puts BEFORE and AFTER side by side, checks that both labels were
fed byte-identical PCM and verified against their SHAs, and writes the
one-page ``RECEIPT.md``.

The pictures are backend direct renderer output: diagnostic evidence of the
wire frames (the same bytes the browser receives), not a screenshot of the
browser panorama.

CI usage (a job with the project environment, e.g. ``uv sync --all-extras``)::

    BEFORE=2dc8702a568bdbc64b7944c2d61a2d33d294c1a6
    AFTER=857aa548dfb4609c950ca724e55c877fc9d4cf0c
    mkdir -p "$WS/tree-before" "$WS/tree-after"
    git -C "$REPO" archive "$BEFORE" | tar -x -C "$WS/tree-before"
    git -C "$REPO" archive "$AFTER"  | tar -x -C "$WS/tree-after"
    PY=target/.venv/bin/python
    H=tmp/core-5384/capture_scope_frames.py
    "$PY" "$H" capture --source "$WS/tree-before" --label before --sha "$BEFORE" \
        --verify-repo "$REPO" --out "$WS/out/before"
    "$PY" "$H" capture --source "$WS/tree-after"  --label after  --sha "$AFTER" \
        --verify-repo "$REPO" --out "$WS/out/after"
    "$PY" "$H" compose --before "$WS/out/before" --after "$WS/out/after" --out "$WS/out/evidence"

Exit status: 0 when everything checked out, 2 when an integrity check failed
(the receipt still names what failed), anything else is a crash.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import platform
import re
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np

SCHEMA = "core-5384-scope-capture/1"

SAMPLE_RATE = 48_000
FFT_SIZE = 4096  # WebServer builds AudioFftSource(fft_size=4096)
FPS = 20  # AudioFftSource default; also what the browser asks, min(20, caps)
HOP = SAMPLE_RATE // FPS
FRAMES = 60  # one frame per 50 ms hop: 3 s of trace/waterfall history
TUNED_HZ = 14_100_000
COLUMNS = 800  # AUDIO_FFT_MIN_COLUMNS (frontend scope-view.ts)
FEATURES = ("ext",)  # the server advertises SCOPE_FEATURES = ("ext",); the browser negotiates it
SOURCE_ID = "audio_fft"  # WebServer.scope_hub registers the audio source under this id
QUIET_DB = -45.0  # audio outside the passband sits 45 dB below the band noise
NOISE_DENSITY = 400.0 / 3000.0**0.5  # LSB per sqrt(Hz): a 3 kHz band has 400 LSB RMS
TONE_DB = 15.0  # the tone's RMS is 15 dB above the in-band noise RMS (as in the fix's tests)
RENDER_WIDTH, SPECTRUM_HEIGHT, WATERFALL_HEIGHT = 800, 200, 400
TAIL = 12  # frames summarised as settled history (0.6 s)
SHAPE = re.compile(r"[0-9a-f]{40}")
RENDERER = "rigplane.scope.render.render_scope_image"


def _fail(message: str) -> None:
    raise SystemExit(f"capture-5384: {message}")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_blob_id(data: bytes) -> str:
    """The id ``git hash-object`` gives ``data`` (a blob)."""
    digest = hashlib.sha1()
    digest.update(b"blob " + str(len(data)).encode("ascii") + b"\0")
    digest.update(data)
    return digest.hexdigest()


def _fmt(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    text = f"{value:,.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


# ---------------------------------------------------------------------------
# Scenarios: the receiver facts (what WebScopePcmTap.facts returns), the
# follow span the browser asks for, and the synthetic audio fed to both trees.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Signal:
    name: str
    seed: int
    band_hz: tuple[float, float]
    tone_hz: float | None
    qsb: bool
    silence: bool = False

    def synth(self, count: int) -> np.ndarray:
        """Return deterministic silence or noise with an optional tone."""
        if self.silence:
            return np.zeros(count, dtype="<i2")
        rng = np.random.default_rng(self.seed)
        spectrum = np.fft.rfft(rng.standard_normal(count))
        frequencies = np.fft.rfftfreq(count, 1 / SAMPLE_RATE)
        outside = (frequencies < self.band_hz[0]) | (frequencies > self.band_hz[1])
        spectrum[outside] *= 10 ** (QUIET_DB / 20)
        spectrum[0] = 0
        noise = np.fft.irfft(spectrum, n=count)
        band_rms = NOISE_DENSITY * (self.band_hz[1] - self.band_hz[0]) ** 0.5
        noise *= band_rms / np.std(noise)
        if self.tone_hz is None:
            return np.rint(noise).astype("<i2")
        seconds = np.arange(count) / SAMPLE_RATE
        envelope = 0.5 + 0.5 * np.cos(2 * np.pi * seconds / (count / SAMPLE_RATE))
        if not self.qsb:
            envelope = 1.0
        tone_rms = band_rms * 10 ** (TONE_DB / 20)
        tone = tone_rms * 2**0.5 * envelope * np.sin(2 * np.pi * self.tone_hz * seconds)
        return np.rint(noise + tone).astype("<i2")

    def band_rms(self) -> float:
        return NOISE_DENSITY * (self.band_hz[1] - self.band_hz[0]) ** 0.5

    def describe(self, count: int) -> dict:
        return {
            "seed": self.seed,
            "samples": count,
            "sample_rate_hz": SAMPLE_RATE,
            "format": "PCM16 signed little-endian mono",
            "silence": self.silence,
            "band_noise_hz": list(self.band_hz),
            "band_noise_rms_lsb": 0 if self.silence else round(self.band_rms(), 3),
            "outside_band_db": QUIET_DB,
            "tone_hz": self.tone_hz,
            "tone_db_over_band_noise_rms": None if self.tone_hz is None else TONE_DB,
            "qsb": "amplitude 0.5 + 0.5 cos(2 pi t / record): full at both ends, gone in the middle"
            if self.qsb
            else "none",
        }


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    mode: str
    low_offset_hz: float
    high_offset_hz: float
    sideband: str
    carrier_offset_hz: float
    span_hz: float
    derivation: str
    signal: Signal
    control: bool = False


SSB_SIGNAL = Signal("ssb", 5900, (0.0, 3000.0), 1000.0, qsb=True)
CW_SIGNAL = Signal("cw", 5911, (28.75, 91.25), 60.0, qsb=True)

SCENARIOS = (
    Scenario(
        "usb-follow-5k",
        "USB, 24 kHz sideband, follow span 5 kHz (zoomed in from 24 kHz), 1 kHz tone",
        "USB",
        0.0,
        24000.0,
        "upper",
        0.0,
        5000.0,
        "USB keeps the whole audio range: audio (0, 24000), carrier offset 0",
        SSB_SIGNAL,
    ),
    Scenario(
        "cw-shifted-60hz",
        "CW, 50 Hz filter, passband shifted down: the window sits at audio 28.75..91.25 Hz, 60 Hz tone",
        "CW",
        -31.25,
        31.25,
        "upper",
        -60.0,
        63.0,
        "centre = CW pitch 300 + IF shift -240 = 60 Hz; carrier offset -60; audio 60 +- 0.625 x 50 = "
        "28.75..91.25 (below the 50 Hz floor at its low edge); the browser asks ceil(1.25 x 50) = 63 Hz",
        CW_SIGNAL,
    ),
    Scenario(
        "lsb-follow-5k",
        "LSB control: the USB row's audio on the lower sideband (RF axis mirrored)",
        "LSB",
        -24000.0,
        0.0,
        "lower",
        0.0,
        5000.0,
        "LSB keeps the whole audio range, mirrored: offsets (-24000, 0), carrier offset 0",
        SSB_SIGNAL,
        control=True,
    ),
)


USB, CW, _LSB = SCENARIOS
SCENARIOS += (
    replace(
        USB,
        id="usb-flat-noise",
        title="USB, full-band flat noise, no tone, follow span 5 kHz",
        signal=Signal("usb-flat-noise", 5384, (0.0, 24000.0), None, qsb=False),
    ),
    replace(
        USB,
        id="usb-silence",
        title="USB, exact digital silence, follow span 5 kHz",
        signal=Signal("usb-silence", 5384, (0.0, 24000.0), None, qsb=False, silence=True),
    ),
    replace(
        CW,
        id="cw-flat-noise",
        title="CW, flat noise over the shifted receiver passband, no tone",
        signal=replace(CW_SIGNAL, name="cw-flat-noise", tone_hz=None, qsb=False),
    ),
)


# ---------------------------------------------------------------------------
# Loading the tree under test
# ---------------------------------------------------------------------------

_NEEDED = (
    "rigplane/__init__.py",
    "rigplane/audio/__init__.py",
    "rigplane/audio/fft_scope.py",
    "rigplane/audio/scope_source.py",
    "rigplane/core/__init__.py",
    "rigplane/core/_optional_deps.py",
    "rigplane/scope/__init__.py",
    "rigplane/scope/hub.py",
    "rigplane/scope/levels.py",
    "rigplane/scope/models.py",
    "rigplane/scope/resample.py",
    "rigplane/scope/render.py",
    "rigplane/web/protocol.py",
)


def _load_project(source: Path) -> SimpleNamespace:
    src = (source / "src").resolve()
    missing = [rel for rel in _NEEDED if not (src / rel).is_file()]
    if missing:
        _fail(f"--source {source} is not a full source tree; missing: {', '.join(missing)}")
    # Keep the archive exact: never write __pycache__ into it.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(src))
    try:
        import rigplane
        import rigplane.audio
        import rigplane.core
        import rigplane.scope
        from rigplane.audio import fft_scope, scope_source
        from rigplane.core import _optional_deps
        from rigplane.scope import hub, levels, models, render, resample
    except ImportError as exc:
        _fail(
            f"cannot import rigplane from {src}: {exc!r}. Use the project environment "
            "(uv sync --all-extras): rigplane/__init__.py reads its version from the "
            "installed distribution metadata at import."
        )
    # The production v2 encoder/decoder, loaded by path so the web package's
    # __init__ (which imports the whole server) stays out of the capture.
    protocol_path = src / "rigplane" / "web" / "protocol.py"
    spec = importlib.util.spec_from_file_location("rigplane._core5384_protocol", protocol_path)
    if spec is None or spec.loader is None:
        _fail(f"cannot load {protocol_path}")
    protocol = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = protocol
    spec.loader.exec_module(protocol)
    modules = {
        "rigplane": rigplane,
        "rigplane.audio": rigplane.audio,
        "rigplane.audio.fft_scope": fft_scope,
        "rigplane.audio.scope_source": scope_source,
        "rigplane.core": rigplane.core,
        "rigplane.core._optional_deps": _optional_deps,
        "rigplane.scope": rigplane.scope,
        "rigplane.scope.hub": hub,
        "rigplane.scope.levels": levels,
        "rigplane.scope.models": models,
        "rigplane.scope.resample": resample,
        "rigplane.scope.render": render,
        "rigplane.web.protocol": protocol,
    }
    foreign = [
        name
        for name, module in modules.items()
        if not Path(module.__file__).resolve().is_relative_to(src)
    ]
    if foreign:
        _fail(f"these modules did not come from {src}: {', '.join(foreign)}")
    return SimpleNamespace(
        modules=modules,
        fft_scope=fft_scope,
        AudioFftSource=scope_source.AudioFftSource,
        AudioPassband=scope_source.AudioPassband,
        ScopeHub=hub.ScopeHub,
        FollowView=models.FollowView,
        Subscription=models.Subscription,
        ScopeFrame=rigplane.scope.ScopeFrame,
        render=render,
        protocol=protocol,
        version=rigplane.__version__,
    )


def _blob_table(project: SimpleNamespace, src: Path) -> dict[str, str]:
    table = {}
    for module in project.modules.values():
        path = Path(module.__file__).resolve()
        table[path.relative_to(src).as_posix()] = _git_blob_id(path.read_bytes())
    return dict(sorted(table.items()))


def _verify_blobs(repo: Path, sha: str, blobs: dict[str, str]) -> dict:
    result = {"mode": "git", "repo": str(repo), "checked": len(blobs), "mismatches": [], "missing": []}
    for rel, blob in blobs.items():
        done = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{sha}:src/{rel}"],
            capture_output=True,
            text=True,
            check=False,
        )
        expected = done.stdout.strip()
        if done.returncode != 0 or not SHAPE.fullmatch(expected):
            result["missing"].append(f"src/{rel}")
        elif expected != blob:
            result["mismatches"].append({"path": f"src/{rel}", "archive": blob, "git": expected})
    return result


# ---------------------------------------------------------------------------
# Capture: synthetic PCM -> AudioFftSource -> ScopeHub -> v2 wire frames
# ---------------------------------------------------------------------------


class _Tap:
    """The PCM tap AudioFftSource acquires (the PcmTap protocol)."""

    def __init__(self) -> None:
        self.callback = None
        self.releases = 0

    async def acquire(self, callback) -> None:
        self.callback = callback

    async def release(self) -> None:
        self.callback = None
        self.releases += 1


class _Clock:
    """The FFT producer's monotonic clock: one frame per hop, like live audio."""

    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _grant(granted) -> dict:
    coverage = None if granted.coverage is None else [granted.coverage.start_hz, granted.coverage.end_hz]
    return {
        "view_hz": [granted.view.start_hz, granted.view.end_hz],
        "coverage_hz": coverage,
        "width": granted.width,
        "max_fps": granted.max_fps,
    }


def _check_round_trip(project: SimpleNamespace, frame, data: bytes) -> None:
    """The saved bytes decode (production decoder) to the frame the hub sent."""
    back = project.protocol.decode_scope_frame_v2(data)
    same = (
        back.source == frame.source
        and back.source_id == frame.source_id
        and back.receiver == frame.receiver
        and back.device_id == frame.device_id
        and back.out_of_range == frame.out_of_range
        and back.epoch == frame.epoch
        and back.seq == frame.seq
        and back.sent_at_ms == frame.sent_at_ms
        and back.width == frame.width
        and back.pixels == frame.pixels
        and (
            back.view_start_hz,
            back.view_end_hz,
            back.coverage_start_hz,
            back.coverage_end_hz,
        )
        == (
            frame.view_start_hz,
            frame.view_end_hz,
            frame.coverage_start_hz,
            frame.coverage_end_hz,
        )
    )
    if not same:
        _fail(f"the v2 round trip changed frame seq {frame.seq}")
    if (back.levels is None) != (frame.levels is None) or (back.audio_axis is None) != (
        frame.audio_axis is None
    ):
        _fail(f"the v2 round trip lost an extension on frame seq {frame.seq}")
    if frame.levels is not None:
        got, want = back.levels, frame.levels
        if (
            got.level_max != want.level_max
            or abs(got.db_floor - want.db_floor) > 1e-3 * max(1.0, abs(want.db_floor))
            or abs(got.db_per_step - want.db_per_step) > 1e-3
        ):
            _fail(f"the v2 round trip changed the levels on frame seq {frame.seq}")
    if frame.audio_axis is not None:
        got, want = back.audio_axis, frame.audio_axis
        if got.carrier_hz != want.carrier_hz or got.lower != want.lower:
            _fail(f"the v2 round trip changed the audio axis on frame seq {frame.seq}")


def _frame_metrics(frame, tone_hz: float | None) -> dict:
    if frame.pixels is None:
        _fail(f"frame seq {frame.seq} carries no pixels (the view misses the coverage)")
    columns = np.frombuffer(frame.pixels, dtype=np.uint8)
    width = len(columns)
    if width != frame.width:
        _fail(f"frame seq {frame.seq}: {width} pixel bytes for width {frame.width}")
    column_hz = (frame.view_end_hz - frame.view_start_hz) / width
    axis = frame.audio_axis
    sign = -1.0 if axis is not None and axis.lower else 1.0
    peak_column = int(columns.argmax())
    peak = int(columns.max())
    noise = float(np.median(columns))
    metrics = {
        "seq": frame.seq,
        "view_hz": [frame.view_start_hz, frame.view_end_hz],
        "coverage_hz": [frame.coverage_start_hz, frame.coverage_end_hz],
        "width": width,
        "px_min": int(columns.min()),
        "px_peak": peak,
        "peak_column": peak_column,
        "peak_audio_hz": None,
        "px_noise_median": round(noise, 2),
        "contrast_px": round(peak - noise, 2),
        "tone_column": None,
        "tone_px": None,
        "db_floor": None,
        "db_ceil": None,
        "audio_axis": None if axis is None else {"carrier_hz": axis.carrier_hz, "lower": axis.lower},
    }
    if axis is not None:
        metrics["peak_audio_hz"] = round(
            float(sign * (frame.view_start_hz + (peak_column + 0.5) * column_hz - axis.carrier_hz)),
            3,
        )
        if tone_hz is not None:
            tone_rf_hz = axis.carrier_hz + sign * tone_hz
            column = int(np.floor((tone_rf_hz - frame.view_start_hz) / column_hz))
            if 0 <= column < width:
                metrics["tone_column"] = column
                metrics["tone_px"] = int(columns[column])
    if frame.levels is not None:
        metrics["db_floor"] = round(float(frame.levels.db_floor), 4)
        metrics["db_ceil"] = round(
            float(frame.levels.db_floor + frame.levels.level_max * frame.levels.db_per_step),
            4,
        )
    return metrics


def _tail(per_frame: list[dict]) -> dict:
    tail = per_frame[-TAIL:]
    tones = [f["tone_px"] for f in tail if f["tone_px"] is not None]
    return {
        "frames": len(tail),
        "contrast_px_median": round(float(np.median([f["contrast_px"] for f in tail])), 2),
        "noise_px_median": round(float(np.median([f["px_noise_median"] for f in tail])), 2),
        "peak_px_min": min(f["px_peak"] for f in tail),
        "peak_px_max": max(f["px_peak"] for f in tail),
        "tone_px_min": min(tones) if tones else None,
        "tone_px_max": max(tones) if tones else None,
    }


async def _capture(
    project: SimpleNamespace, scenario: Scenario, samples: np.ndarray
) -> tuple[dict, list]:
    # Exactly the facts WebScopePcmTap.facts returns for the scenario's mode.
    facts = project.AudioPassband(
        TUNED_HZ,
        scenario.low_offset_hz,
        scenario.high_offset_hz,
        scenario.sideband,
        scenario.carrier_offset_hz,
    )
    tap = _Tap()
    source = project.AudioFftSource(tap, lambda: facts)
    wire: list[tuple[object, bytes]] = []

    def encoder(frame):
        data = project.protocol.encode_scope_frame_v2(frame)
        wire.append((frame, data))
        return data

    hub = project.ScopeHub(encoder=encoder)
    hub.register(SOURCE_ID, source)
    request = project.Subscription(
        SOURCE_ID,
        None,
        project.FollowView("vfo", scenario.span_hz),
        COLUMNS,
        FPS,
        features=FEATURES,
    )
    sub = await hub.subscribe(request)
    grant_initial = _grant(sub.granted)

    fft_size = source._fft_size
    hop = source.producer._hop_size
    if (fft_size, hop) != (FFT_SIZE, HOP):
        _fail(f"AudioFftSource is {fft_size}-point with hop {hop}; the harness assumes {FFT_SIZE}/{HOP}")
    # The producer rate-limits frames on time.monotonic(); drive that clock by
    # hand so every hop yields exactly one frame whatever the runner's speed
    # (the technique of the repository's own audio scope tests).
    clock = _Clock(1.0)
    real_time = project.fft_scope.time
    project.fft_scope.time = SimpleNamespace(monotonic=clock)
    try:
        tap.callback(samples[:fft_size].tobytes())
        for start in range(fft_size, len(samples), hop):
            clock.now += 0.06
            tap.callback(samples[start : start + hop].tobytes())
        # The level mapper's estimation range: what the producer's own method
        # returns now, what the mapper was last given, and the audio range
        # the source asked for.
        method_bins = source.producer._inband_bins()
        mapper_bins = source.producer._mapper._inband_bins
        audio_range = source.producer._inband_range_hz
        estimator = {
            "method": [int(method_bins[0]), int(method_bins[1])],
            "mapper": [int(mapper_bins[0]), int(mapper_bins[1])],
            "audio_range_hz": [float(audio_range[0]), float(audio_range[1])],
        }
        native_width = source._native_width
        grant_final = _grant(sub.granted)
    finally:
        project.fft_scope.time = real_time
        await sub.close()
    if tap.releases != 1:
        _fail(f"the PCM tap was released {tap.releases} times, expected 1")
    expected = 1 + (len(samples) - fft_size) // hop
    if len(wire) != expected:
        _fail(f"{scenario.id}: {len(wire)} wire frames for {expected} hops")
    frames = [frame for frame, _ in wire]
    for index, (frame, data) in enumerate(wire, start=1):
        if frame.seq != index:
            _fail(f"{scenario.id}: frame {index} carries seq {frame.seq}")
        _check_round_trip(project, frame, data)
    per_frame = [_frame_metrics(frame, scenario.signal.tone_hz) for frame in frames]
    widths = {f["width"] for f in per_frame}
    views = {tuple(f["view_hz"]) for f in per_frame}
    if len(widths) != 1 or len(views) != 1:
        _fail(f"{scenario.id}: the grant changed during the capture: widths {widths}, views {views}")
    bin_hz = SAMPLE_RATE / FFT_SIZE
    lo, hi = estimator["method"]
    last = per_frame[-1]
    axis = last["audio_axis"]
    sign = -1.0 if axis is not None and axis["lower"] else 1.0
    receipt = {
        "id": scenario.id,
        "title": scenario.title,
        "control": scenario.control,
        "facts": {
            "mode": scenario.mode,
            "tuned_hz": TUNED_HZ,
            "low_offset_hz": scenario.low_offset_hz,
            "high_offset_hz": scenario.high_offset_hz,
            "sideband": scenario.sideband,
            "carrier_offset_hz": scenario.carrier_offset_hz,
            "derivation": scenario.derivation,
        },
        "subscription": {
            "source_id": SOURCE_ID,
            "receiver": None,
            "view": {"follow": "vfo", "spanHz": scenario.span_hz},
            "width": COLUMNS,
            "maxFps": FPS,
            "features": list(FEATURES),
        },
        "frames": {"expected": expected, "captured": len(wire)},
        "estimator_bins": {
            **estimator,
            "bin_hz": bin_hz,
            "method_hz": [lo * bin_hz, (hi + 1) * bin_hz],
            "note": "inclusive rFFT bin range of the level estimate (AudioFftScope._inband_bins); "
            "method_hz is the audio the bins cover",
        },
        "native_width": native_width,
        "grant_initial": grant_initial,
        "grant_final": grant_final,
        "tone_audio_hz": scenario.signal.tone_hz,
        "tone_in_view": last["tone_column"] is not None,
        "audio_shown_hz": {
            "left": round(float(sign * (last["view_hz"][0] - axis["carrier_hz"])), 3) if axis else None,
            "right": round(float(sign * (last["view_hz"][1] - axis["carrier_hz"])), 3) if axis else None,
            "runs": "right to left (lower sideband)" if sign < 0 else "left to right",
        },
        "last_frame": last,
        "tail": _tail(per_frame),
        "per_frame": [
            {
                key: frame[key]
                for key in (
                    "seq",
                    "px_peak",
                    "px_noise_median",
                    "contrast_px",
                    "peak_audio_hz",
                    "tone_px",
                    "db_floor",
                    "db_ceil",
                )
            }
            for frame in per_frame
        ],
    }
    return receipt, frames


# ---------------------------------------------------------------------------
# Rendering with the project's backend renderer, plus a text caption
# ---------------------------------------------------------------------------


def _pil():
    try:
        from PIL import Image, ImageDraw, ImageFont
        from PIL.PngImagePlugin import PngInfo
    except ImportError as exc:  # pragma: no cover - environment problem
        _fail(f"Pillow is required for the project renderer (uv sync --all-extras provides it): {exc}")
    return Image, ImageDraw, ImageFont, PngInfo


def _font(ImageFont, size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1 has no sized default font
        return ImageFont.load_default()


def _text_image(lines: list[str], fill=(235, 235, 235), min_width: int = 0):
    """A black strip of left-aligned ASCII text; its width fits the longest line."""
    Image, ImageDraw, ImageFont, _ = _pil()
    font = _font(ImageFont, 13)
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    boxes = [probe.textbbox((0, 0), line, font=font) for line in lines]
    line_height = max(box[3] for box in boxes) + 6
    pad = 8
    width = max(min_width, max(box[2] for box in boxes) + 2 * pad)
    image = Image.new("RGB", (width, pad + line_height * len(lines) + pad), (0, 0, 0))
    draw = ImageDraw.Draw(image)
    y = pad
    for line in lines:
        draw.text((pad, y), line, fill=fill, font=font)
        y += line_height
    return image


def lo_hi(est: dict) -> str:
    lo, hi = est["method"]
    return f"{lo}..{hi}"


def _caption(receipt: dict, label: str, sha: str) -> list[str]:
    """ASCII lines (Pillow's default font) stamped above the rendered frames."""
    facts = receipt["facts"]
    last = receipt["last_frame"]
    est = receipt["estimator_bins"]
    grant = receipt["grant_final"]
    shown = receipt["audio_shown_hz"]
    generator = receipt["pcm"]["generator"]
    band = generator["band_noise_hz"]
    tone = receipt["tone_audio_hz"]
    tone_text = (
        f"{_fmt(tone, 0)} Hz tone column {last['tone_column']} = {last['tone_px']} px"
        if receipt["tone_in_view"]
        else f"{_fmt(tone, 0)} Hz tone: OUTSIDE this view"
    )
    if generator["silence"]:
        signal_text = "exact digital silence"
        tone_text = "no reference tone"
    else:
        signal_text = f"band noise {band[0]:g}..{band[1]:g} Hz"
        if tone is None:
            signal_text += ", no tone"
            tone_text = "no reference tone"
        else:
            signal_text += f", tone {tone:g} Hz"
    return [
        f"Core #5384 diagnostic capture | {label.upper()} | source SHA {sha}",
        f"{receipt['id']}: {receipt['title']}" + (" [CONTROL]" if receipt["control"] else ""),
        f"facts: {facts['mode']}, dial {_fmt(TUNED_HZ, 0)} Hz, passband offsets {_fmt(facts['low_offset_hz'])}.."
        f"{_fmt(facts['high_offset_hz'])} Hz, carrier offset {_fmt(facts['carrier_offset_hz'])} Hz"
        f" = audio {est['audio_range_hz'][0]:g}..{est['audio_range_hz'][1]:g} Hz",
        f"subscribe: audio_fft follow vfo span {_fmt(receipt['subscription']['view']['spanHz'], 0)} Hz, "
        f"{COLUMNS} cols, {FPS} fps, ext",
        f"granted view {_fmt(grant['view_hz'][0], 0)}..{_fmt(grant['view_hz'][1], 0)} Hz, {grant['width']} cols | "
        f"wire coverage {_fmt(last['coverage_hz'][0], 0)}..{_fmt(last['coverage_hz'][1], 0)} Hz | "
        f"{receipt['frames']['captured']} frames, one per 50 ms hop",
        f"audio shown {_fmt(shown['left'])}..{_fmt(shown['right'])} Hz ({shown['runs']}) | "
        f"estimator bins {lo_hi(est)} = {_fmt(est['method_hz'][0])}..{_fmt(est['method_hz'][1])} Hz "
        f"(bin {_fmt(est['bin_hz'])} Hz)",
        f"input: synthetic PCM16 48 kHz sha256 {receipt['pcm']['sha256'][:12]}, {signal_text}",
        f"last frame: peak {last['px_peak']} px @ {_fmt(last['peak_audio_hz'], 0)} Hz audio | noise median "
        f"{_fmt(last['px_noise_median'], 1)} px | contrast {_fmt(last['contrast_px'], 1)} px",
        f"last frame: dB window {_fmt(last['db_floor'], 1)}..{_fmt(last['db_ceil'], 1)} | {tone_text}",
        "renderer: rigplane.scope.render.render_scope_image (backend direct renderer): diagnostic evidence of the",
        "wire frames the server sends; NOT a screenshot of the browser panorama (SpectrumPanel)",
    ]


def _render(project: SimpleNamespace, frames: list, caption: list[str], stamp: dict, path: Path) -> dict:
    Image, _, _, PngInfo = _pil()
    scope_frames = [
        project.ScopeFrame(
            receiver=0,
            mode=0,
            start_freq_hz=int(round(frame.view_start_hz)),
            end_freq_hz=int(round(frame.view_end_hz)),
            pixels=frame.pixels,
            out_of_range=frame.out_of_range,
        )
        for frame in frames
    ]
    body = project.render.render_scope_image(
        scope_frames,
        width=RENDER_WIDTH,
        spectrum_height=SPECTRUM_HEIGHT,
        waterfall_height=WATERFALL_HEIGHT,
        theme="classic",
    )
    header = _text_image(caption, min_width=RENDER_WIDTH)
    image = Image.new("RGB", (max(header.width, body.width), header.height + body.height), (0, 0, 0))
    image.paste(header, (0, 0))
    image.paste(body, (0, header.height))
    info = PngInfo()
    for key, value in stamp.items():
        info.add_text(key, value)
    image.save(path, "PNG", pnginfo=info)
    data = path.read_bytes()
    return {
        "file": path.name,
        "sha256": _sha256(data),
        "bytes": len(data),
        "width": image.width,
        "height": image.height,
    }


# ---------------------------------------------------------------------------
# capture / compose commands
# ---------------------------------------------------------------------------


def _environment() -> dict:
    import PIL

    return {
        "python": platform.python_version(),
        "numpy": np.__version__,
        "pillow": PIL.__version__,
        "platform": platform.platform(),
    }


def cmd_capture(args: argparse.Namespace) -> int:
    if not SHAPE.fullmatch(args.sha):
        _fail("--sha must be a 40-character lowercase commit SHA")
    unknown = sorted(set(args.scenario or ()) - {s.id for s in SCENARIOS})
    if unknown:
        _fail(f"unknown scenario(s): {', '.join(unknown)}; known: {', '.join(s.id for s in SCENARIOS)}")
    source = Path(args.source).resolve()
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "pcm").mkdir(exist_ok=True)
    project = _load_project(source)
    blobs = _blob_table(project, (source / "src").resolve())
    if args.verify_repo:
        blob_check = _verify_blobs(Path(args.verify_repo).resolve(), args.sha, blobs)
    else:
        blob_check = {"mode": "none", "checked": len(blobs), "mismatches": [], "missing": []}
    scenarios = [s for s in SCENARIOS if not args.scenario or s.id in args.scenario]
    count = FFT_SIZE + (FRAMES - 1) * HOP
    pcm_files: dict[str, dict] = {}
    receipts = []
    for scenario in scenarios:
        signal = scenario.signal
        if signal.name not in pcm_files:
            data = signal.synth(count).tobytes()
            (out_dir / "pcm" / f"{signal.name}.s16").write_bytes(data)
            pcm_files[signal.name] = {
                "file": f"pcm/{signal.name}.s16",
                "sha256": _sha256(data),
                "generator": signal.describe(count),
            }
        # Both the file and the feed come from the same bytes.
        samples = np.frombuffer((out_dir / "pcm" / f"{signal.name}.s16").read_bytes(), dtype="<i2")
        receipt, frames = asyncio.run(_capture(project, scenario, samples))
        receipt["pcm"] = pcm_files[signal.name]
        np.savez(
            out_dir / f"{scenario.id}.frames.npz",
            pixels=np.stack([np.frombuffer(f.pixels, dtype=np.uint8) for f in frames]),
            view_hz=np.array([receipt["last_frame"]["view_hz"]]),
            coverage_hz=np.array([receipt["last_frame"]["coverage_hz"]]),
        )
        last_bytes = project.protocol.encode_scope_frame_v2(frames[-1])
        (out_dir / f"{scenario.id}.last-frame.bin").write_bytes(last_bytes)
        receipt["artifacts"] = {
            "frames_npz": f"{scenario.id}.frames.npz",
            "last_frame_bin": f"{scenario.id}.last-frame.bin",
            "last_frame_bin_sha256": _sha256(last_bytes),
            "last_frame_bin_bytes": len(last_bytes),
        }
        caption = _caption(receipt, args.label, args.sha)
        receipt["png"] = _render(
            project,
            frames,
            caption,
            {
                "Title": f"Core #5384 diagnostic capture {args.label}: {scenario.id}",
                "SourceSHA": args.sha,
                "Label": args.label,
                "Scenario": scenario.id,
                "Renderer": RENDERER,
                "Description": " | ".join(caption),
            },
            out_dir / f"{scenario.id}.png",
        )
        receipts.append(receipt)
        last = receipt["last_frame"]
        print(
            f"[{scenario.id}] estimator bins {lo_hi(receipt['estimator_bins'])}; view "
            f"{_fmt(last['view_hz'][0], 0)}..{_fmt(last['view_hz'][1], 0)} Hz, {last['width']} cols; "
            f"last frame peak {last['px_peak']} px @ {_fmt(last['peak_audio_hz'], 0)} Hz audio, noise median "
            f"{_fmt(last['px_noise_median'], 1)} px, contrast {_fmt(last['contrast_px'], 1)} px; "
            f"{receipt['png']['file']} {receipt['png']['bytes']} bytes"
        )
    harness = Path(__file__).resolve()
    receipt_document = {
        "schema": SCHEMA,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "label": args.label,
        "sha": args.sha,
        "source_path": str(source),
        "harness": {"file": harness.name, "sha256": _sha256(harness.read_bytes())},
        "environment": _environment(),
        "installed_distribution_version": project.version,
        "installed_distribution_version_note": "metadata of the installed package, read by rigplane/__init__ "
        "for __version__ only; the code itself came from --source, see project_modules_git_blob",
        "project_modules_git_blob": blobs,
        "blob_check": blob_check,
        "constants": {
            "sample_rate_hz": SAMPLE_RATE,
            "fft_size": FFT_SIZE,
            "fps": FPS,
            "hop_samples": HOP,
            "frames": FRAMES,
            "tuned_hz": TUNED_HZ,
            "columns": COLUMNS,
            "features": list(FEATURES),
            "noise_density_lsb_per_sqrt_hz": round(NOISE_DENSITY, 4),
            "tone_db_over_band_noise_rms": TONE_DB,
            "outside_band_db": QUIET_DB,
            "renderer": RENDERER,
            "render_width": RENDER_WIDTH,
            "spectrum_height": SPECTRUM_HEIGHT,
            "waterfall_height": WATERFALL_HEIGHT,
        },
        "scenarios": receipts,
    }
    (out_dir / "receipt.json").write_text(json.dumps(receipt_document, indent=1) + "\n")
    print(f"{args.label}: {len(receipts)} scenario(s) -> {out_dir}")
    for item in blob_check["mismatches"]:
        print(
            f"capture-5384: blob mismatch {item['path']}: archive {item['archive']} != git {item['git']}",
            file=sys.stderr,
        )
    if blob_check["missing"]:
        print(
            "capture-5384: the SHA or its blobs are not in --verify-repo (git -C <repo> fetch origin <sha>): "
            + ", ".join(blob_check["missing"]),
            file=sys.stderr,
        )
    return 2 if blob_check["mismatches"] or blob_check["missing"] else 0


def _load_receipt(directory: Path) -> dict:
    path = directory / "receipt.json"
    if not path.is_file():
        _fail(f"{path} is missing")
    document = json.loads(path.read_text())
    if document.get("schema") != SCHEMA:
        _fail(f"{path}: schema {document.get('schema')!r} is not {SCHEMA}")
    return document


def _tone_result(case: dict) -> str:
    if case["tone_audio_hz"] is None:
        return "no tone in input"
    if not case["tone_in_view"]:
        return "outside the view"
    return f"{case['last_frame']['tone_px']} px"


def _row(name: str, before: str, after: str) -> str:
    return f"| {name} | {before} | {after} |"


def _pair(values) -> str:
    return "n/a" if values is None else f"{_fmt(values[0], 0)} ... {_fmt(values[1], 0)}"


def _side_by_side(title: str, lines: list[str], left: Path, right: Path, out: Path) -> None:
    Image, _, _, PngInfo = _pil()
    with Image.open(left) as image:
        left_image = image.convert("RGB")
    with Image.open(right) as image:
        right_image = image.convert("RGB")
    header = _text_image(lines, fill=(255, 220, 120))
    gap = 12
    canvas = Image.new(
        "RGB",
        (left_image.width + gap + right_image.width, header.height + max(left_image.height, right_image.height)),
        (0, 0, 0),
    )
    canvas.paste(header, (0, 0))
    canvas.paste(left_image, (0, header.height))
    canvas.paste(right_image, (left_image.width + gap, header.height))
    info = PngInfo()
    info.add_text("Title", title)
    canvas.save(out, "PNG", pnginfo=info)


def cmd_compose(args: argparse.Namespace) -> int:
    before_dir, after_dir, out_dir = (Path(p).resolve() for p in (args.before, args.after, args.out))
    before, after = _load_receipt(before_dir), _load_receipt(after_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    problems = []
    if (before["label"], after["label"]) != ("before", "after"):
        problems.append(f"labels are {before['label']!r}/{after['label']!r}, expected 'before'/'after'")
    if before["sha"] == after["sha"]:
        problems.append("both labels name the same SHA")
    if before["harness"]["sha256"] != after["harness"]["sha256"]:
        problems.append("the two captures ran different harness files")
    notes = []
    for key in ("python", "numpy", "pillow"):
        if before["environment"].get(key) != after["environment"].get(key):
            notes.append(
                f"{key}: {before['environment'].get(key)} (before) vs {after['environment'].get(key)} (after)"
            )
    for side, document in (("before", before), ("after", after)):
        check = document["blob_check"]
        if check.get("mode") != "git":
            problems.append(f"{side}: its source tree was not checked against the SHA (no --verify-repo)")
        elif check.get("missing") or check.get("mismatches"):
            problems.append(f"{side}: source blobs did not match the SHA (see its receipt.json)")
    after_by_id = {s["id"]: s for s in after["scenarios"]}
    pairs = []
    for left in before["scenarios"]:
        right = after_by_id.get(left["id"])
        if right is None:
            problems.append(f"scenario {left['id']} is missing from the after capture")
            continue
        if left["pcm"]["sha256"] != right["pcm"]["sha256"]:
            problems.append(
                f"{left['id']}: the PCM differs between labels "
                f"({left['pcm']['sha256'][:12]} vs {right['pcm']['sha256'][:12]})"
            )
        if left["pcm"]["generator"] != right["pcm"]["generator"]:
            problems.append(f"{left['id']}: the PCM generator parameters differ between labels")
        if left["frames"]["captured"] != right["frames"]["captured"]:
            problems.append(
                f"{left['id']}: {left['frames']['captured']} vs {right['frames']['captured']} frames"
            )
        if left["subscription"] != right["subscription"]:
            problems.append(f"{left['id']}: the subscription differs between labels")
        name = f"{left['id']}.before-after.png"
        title = (
            f"Core #5384 | {left['id']} | LEFT: BEFORE {before['sha'][:12]} | RIGHT: AFTER {after['sha'][:12]}"
        )
        _side_by_side(
            title,
            [
                title,
                "diagnostic evidence: backend direct renderer output of the captured wire frames, not the browser panorama",
            ],
            before_dir / left["png"]["file"],
            after_dir / right["png"]["file"],
            out_dir / name,
        )
        pairs.append((left, right, name))
    before["receipt_sha256"] = _sha256((before_dir / "receipt.json").read_bytes())
    after["receipt_sha256"] = _sha256((after_dir / "receipt.json").read_bytes())
    lines = [
        "# Core #5384: before/after evidence (audio FFT scope frames)",
        "",
        "**What these pictures are.** Diagnostic evidence produced by `capture_scope_frames.py` inside CI. Every",
        "picture is the project's backend renderer (`rigplane.scope.render.render_scope_image`) applied to the",
        "frames the server code at the named SHA really sent through `AudioFftSource` and `ScopeHub`; nothing is",
        "drawn by hand. They are **not** screenshots of the browser panorama (SpectrumPanel): they show the wire",
        "frames the browser receives (the follow view window, the max-hold columns, the adaptive level window),",
        "which is where both fixes act.",
        "",
    ]
    if problems:
        lines += ["**INVALID: integrity checks failed. Do not use these pictures as evidence.**", ""]
        lines += [f"- {problem}" for problem in problems]
        lines.append("")
    lines += [
        f"- BEFORE: `{before['sha']}` (receipt `{before_dir / 'receipt.json'}`, sha256 `{before['receipt_sha256'][:16]}`)",
        f"- AFTER: `{after['sha']}` (receipt `{after_dir / 'receipt.json'}`, sha256 `{after['receipt_sha256'][:16]}`)",
        f"- Environment: Python {before['environment']['python']}, numpy {before['environment']['numpy']}, "
        f"Pillow {before['environment']['pillow']}; {before['environment']['platform']}",
        f"- Harness `capture_scope_frames.py` sha256 `{before['harness']['sha256']}`",
        "",
        "## What was fed",
        "",
        f"Each scenario feeds byte-identical deterministic PCM16 mono at 48 kHz to both sources (sha256 compared). "
        f"Each pair captures {FRAMES} frames, one per 50 ms hop, through the production ScopeHub and v2 encoder. "
        "The per-side receipt identifies the generator, including whether a reference tone or silence was used.",
        "",
    ]
    for left, right, name in pairs:
        tag = " (control)" if left["control"] else ""
        lines += [f"## {left['id']}{tag}", "", f"![{left['id']} before/after]({name})", ""]
        lines += [
            f"{left['title']}.",
            "",
            f"Before: `{before_dir / left['png']['file']}`; after: `{after_dir / right['png']['file']}`; synthetic "
            f"input `{left['pcm']['file']}` sha256 `{left['pcm']['sha256'][:16]}` (identical on both sides).",
            "",
            "| | BEFORE | AFTER |",
            "|---|---|---|",
            _row("granted view (Hz)", _pair(left["grant_final"]["view_hz"]), _pair(right["grant_final"]["view_hz"])),
            _row(
                "audio shown, left edge ... right edge (Hz)",
                f"{_fmt(left['audio_shown_hz']['left'], 0)} ... {_fmt(left['audio_shown_hz']['right'], 0)}",
                f"{_fmt(right['audio_shown_hz']['left'], 0)} ... {_fmt(right['audio_shown_hz']['right'], 0)}",
            ),
            _row("wire coverage (Hz)", _pair(left["last_frame"]["coverage_hz"]), _pair(right["last_frame"]["coverage_hz"])),
            _row("columns granted", str(left["grant_final"]["width"]), str(right["grant_final"]["width"])),
            _row("native bins in the passband", str(left["native_width"]), str(right["native_width"])),
            _row(
                "estimator bins (inclusive) and the audio they cover",
                f"{lo_hi(left['estimator_bins'])} = {_fmt(left['estimator_bins']['method_hz'][0])}.."
                f"{_fmt(left['estimator_bins']['method_hz'][1])} Hz",
                f"{lo_hi(right['estimator_bins'])} = {_fmt(right['estimator_bins']['method_hz'][0])}.."
                f"{_fmt(right['estimator_bins']['method_hz'][1])} Hz",
            ),
            _row(
                "last frame: peak",
                f"{left['last_frame']['px_peak']} px @ {_fmt(left['last_frame']['peak_audio_hz'], 0)} Hz audio",
                f"{right['last_frame']['px_peak']} px @ {_fmt(right['last_frame']['peak_audio_hz'], 0)} Hz audio",
            ),
            _row(
                "last frame: noise median / contrast",
                f"{_fmt(left['last_frame']['px_noise_median'], 1)} px / {_fmt(left['last_frame']['contrast_px'], 1)} px",
                f"{_fmt(right['last_frame']['px_noise_median'], 1)} px / {_fmt(right['last_frame']['contrast_px'], 1)} px",
            ),
            _row(
                "reference tone",
                _tone_result(left),
                _tone_result(right),
            ),
            _row(
                "last frame: dB window, floor ... ceiling",
                f"{_fmt(left['last_frame']['db_floor'], 1)} ... {_fmt(left['last_frame']['db_ceil'], 1)}",
                f"{_fmt(right['last_frame']['db_floor'], 1)} ... {_fmt(right['last_frame']['db_ceil'], 1)}",
            ),
            _row(
                f"last {TAIL} frames: contrast median (peak min ... max)",
                f"{_fmt(left['tail']['contrast_px_median'], 1)} px ({left['tail']['peak_px_min']} ... "
                f"{left['tail']['peak_px_max']} px)",
                f"{_fmt(right['tail']['contrast_px_median'], 1)} px ({right['tail']['peak_px_min']} ... "
                f"{right['tail']['peak_px_max']} px)",
            ),
            "",
            f"Facts: {left['facts']['derivation']}. Follow span {_fmt(left['subscription']['view']['spanHz'], 0)} Hz.",
            "",
        ]
    before_blobs, after_blobs = before["project_modules_git_blob"], after["project_modules_git_blob"]
    changed = [path for path in sorted(before_blobs) if before_blobs[path] != after_blobs.get(path)]
    lines += ["## Source identity", ""]
    if changed:
        lines += [
            "- BEFORE: " + ", ".join(f"`{path}` `{before_blobs[path][:12]}`" for path in changed),
            "- AFTER: " + ", ".join(f"`{path}` `{after_blobs[path][:12]}`" for path in changed),
            "Only these consumed modules differ between the two trees. Every other consumed module has the same "
            "git blob on both sides. Full blob ids and the git verification result are in each side's "
            "`receipt.json` (`project_modules_git_blob`, `blob_check`).",
        ]
    else:
        lines += ["No consumed module differs between the two trees."]
    lines += [
        "",
        "## Reproduce",
        "",
        "```sh",
        f"git -C \"$REPO\" archive {before['sha']} | tar -x -C \"$WS/tree-before\"",
        f"git -C \"$REPO\" archive {after['sha']} | tar -x -C \"$WS/tree-after\"",
        f"target/.venv/bin/python capture_scope_frames.py capture --source \"$WS/tree-before\" --label before "
        f"--sha {before['sha']} --verify-repo \"$REPO\" --out \"$WS/out/before\"",
        f"target/.venv/bin/python capture_scope_frames.py capture --source \"$WS/tree-after\" --label after "
        f"--sha {after['sha']} --verify-repo \"$REPO\" --out \"$WS/out/after\"",
        "target/.venv/bin/python capture_scope_frames.py compose --before \"$WS/out/before\" "
        "--after \"$WS/out/after\" --out \"$WS/out/evidence\"",
        "```",
        "",
    ]
    if notes:
        lines += ["## Notes", ""] + [f"- {note}" for note in notes] + [""]
    (out_dir / "RECEIPT.md").write_text("\n".join(lines))
    for problem in problems:
        print(f"compose-5384: {problem}", file=sys.stderr)
    print(f"composed {len(pairs)} scenario(s) -> {out_dir}")
    return 2 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Core #5384 before/after diagnostic capture of audio FFT scope frames."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture", help="capture wire frames from one source tree and render them")
    capture.add_argument("--source", required=True, help="git archive (exact tree) of the SHA under test")
    capture.add_argument("--label", required=True, choices=("before", "after"))
    capture.add_argument("--sha", required=True, help="the 40-character commit SHA the archive was made from")
    capture.add_argument("--verify-repo", help="git checkout that has the SHA; consumed blobs are checked against it")
    capture.add_argument("--out", required=True, help="output directory for this label")
    capture.add_argument("--scenario", action="append", help="run only this scenario id (repeatable)")
    compose = commands.add_parser("compose", help="side-by-side pictures and the one-page receipt")
    compose.add_argument("--before", required=True, help="the capture --out directory of label before")
    compose.add_argument("--after", required=True, help="the capture --out directory of label after")
    compose.add_argument("--out", required=True, help="evidence directory (PNG pairs and RECEIPT.md)")
    args = parser.parse_args(argv)
    return {"capture": cmd_capture, "compose": cmd_compose}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())

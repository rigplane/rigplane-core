"""Generate RF-mapped audio render fixtures through the actual PCM and hub path."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, TypedDict
from unittest.mock import patch

import numpy as np

from rigplane.audio import fft_scope
from rigplane.audio.scope_source import AudioFftSource
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.scope.hub import ScopeHub
from rigplane.scope.models import ScopeWireFrame, Subscription, View
from rigplane.testing.timing import ManualClock
from rigplane.web.protocol import encode_scope_frame_v2
from rigplane.web.scope_sources import WebScopePcmTap
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.scope_golden import scope_golden_document


class AudioPassbandJson(TypedDict):
    tunedHz: float
    carrierOffsetHz: float
    sideband: Literal["upper", "lower", "both"]
    lowOffsetHz: float
    highOffsetHz: float


class InputJson(TypedDict):
    mode: str
    cwPitchHz: int | None
    sampleRateHz: int
    fftSize: int
    toneHz: int
    filterWidthHz: int


class RenderSidecar(TypedDict):
    frame: dict[str, Any]
    audioPassband: AudioPassbandJson
    input: InputJson


class PcmInput:
    callback: Callable[[bytes], None] | None = None

    async def acquire(self, callback: Callable[[bytes], None]) -> None:
        self.callback = callback

    async def release(self) -> None:
        self.callback = None


async def generate(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    # MOR-5865 `audio-cw-tone`: the plain Icom CW name at a 600 Hz pitch. The
    # 1200 Hz default filter is twice the pitch, so the passband is audio
    # 0..1200 Hz and a station on the pitch is in its middle.
    # Unknown SSB edges retain the legacy FFT. Qualified CW uses a longer
    # aperture and projects onto the requested columns after FIR warm-up.
    for name, mode, pitch, width, tone, windows in (
        ("audio-usb-tone", "USB", None, 2400, 1000, 1),
        ("audio-lsb-tone", "LSB", None, 2400, 1000, 1),
        ("audio-cwu-tone", "CW-U", 700, 2400, 1000, 5),
        ("audio-cwl-tone", "CW-L", 700, 2400, 1000, 5),
        ("audio-cw-tone", "CW", 600, 1200, 600, 3),
    ):
        server = WebServer(None, WebConfig(radio_model="ic7300"))
        inputs: InputJson = {
            "mode": mode,
            "cwPitchHz": pitch,
            "sampleRateHz": 48000,
            "fftSize": 2048,
            "toneHz": tone,
            "filterWidthHz": width,
        }
        observed = [
            (FieldPath.active("0", "freq_mode", field), value)
            for field, value in (
                ("freq_hz", 14_100_000),
                ("mode", mode),
                ("filter_width", width),
            )
        ]
        if pitch is not None:
            observed.append((FieldPath.global_("operator_controls", "cw_pitch"), pitch))
        for path, value in observed:
            server.command_state_store.apply_current(
                Observation(
                    path=path,
                    value=value,
                    source=SourceMetadata(source="poll_response", provider="test"),
                    timestamp_monotonic=1,
                )
            )
        mapping = WebScopePcmTap(server, sample_rate=inputs["sampleRateHz"]).facts
        facts = mapping()
        tap = PcmInput()
        source = AudioFftSource(
            tap, mapping, fft_size=inputs["fftSize"], sample_rate=inputs["sampleRateHz"]
        )
        frames: list[ScopeWireFrame] = []

        def encode(frame: ScopeWireFrame) -> bytes:
            frames.append(frame)
            return bytes(encode_scope_frame_v2(frame))

        hub = ScopeHub(encoder=encode)
        hub.register("audio_fft", source)
        view = View(
            facts.tuned_hz + facts.low_offset_hz, facts.tuned_hz + facts.high_offset_hz
        )
        sub = await hub.subscribe(Subscription("audio_fft", None, view, 2048, 20))
        try:
            pcm = (
                (
                    16000
                    * np.sin(
                        2
                        * np.pi
                        * inputs["toneHz"]
                        * np.arange(inputs["fftSize"] if pitch is None else 16384)
                        / inputs["sampleRateHz"]
                    )
                )
                .astype("<i2")
                .tobytes()
            )
            assert tap.callback is not None
            with patch.object(
                fft_scope, "time", SimpleNamespace(monotonic=ManualClock(1))
            ):
                tap.callback(pcm)
            # A qualified CW frame reaches the socket as its render, which
            # the hub schedules on the loop; legacy modes encode directly.
            await asyncio.sleep(0)
            # First chunk (16384 samples): CW-U/L decimation 7, first_end 928, period 343 outputs -> due 928/1271/1614/1957/2300 of 2336 = 5 windows; CW decimation 11, first_end 935, period ~219 -> due 935/1154/1372 of 1488 = 3; natives take seq 1..N, so the first render (kept) is seq N+1.
            assert len(frames) == windows
            frame = frames[0]
            wire = await sub.receive()
            assert frame.width == len(frame.pixels or b"")
            fields = scope_golden_document(frame)
            sidecar: RenderSidecar = {
                "frame": fields,
                "audioPassband": {
                    "tunedHz": facts.tuned_hz,
                    "carrierOffsetHz": facts.carrier_offset_hz,
                    "sideband": facts.sideband,
                    "lowOffsetHz": facts.low_offset_hz,
                    "highOffsetHz": facts.high_offset_hz,
                },
                "input": inputs,
            }
            destination.joinpath(name + ".bin").write_bytes(wire)
            destination.joinpath(name + ".json").write_text(
                json.dumps(sidecar, separators=(",", ":")) + "\n"
            )
        finally:
            await sub.close()


if __name__ == "__main__":
    asyncio.run(generate(Path(__file__).parent))

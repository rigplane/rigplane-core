import asyncio
import runpy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import numpy as np
import pytest

from rigplane.audio import fft_scope
from rigplane.audio.scope_source import AudioFftSource, AudioPassband
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime.radio_scope_source import RadioScopeSource
from rigplane.scope import ScopeFrame
from rigplane.scope.hub import ScopeHub
from rigplane.scope.models import (
    Coverage,
    GrantedView,
    NativeFrame,
    SourceCapabilities,
    Subscription,
    View,
    ViewRenderingSource,
)
from rigplane.sdr.fake import FakeIqSource
from rigplane.sdr.scope_source import IqFftSource
from rigplane.testing.timing import await_until
from rigplane.web.protocol import decode_scope_frame_v2, encode_scope_frame_v2
from rigplane.web.server import WebConfig, WebServer

from tests.scope.test_audio_scope_source import Tap
from tests.scope.test_radio_scope_source import Writer


REFERENCE_DECODE = runpy.run_path(
    str(Path(__file__).parents[1] / "fixtures/scope-wire/reference_decoder.py")
)["decode"]


@pytest.mark.timeout(15)
async def test_scope_websocket_negotiates_levels_per_client(virtual_clock):
    provider = FakeIqSource(
        center_freq_hz=14_100_000,
        sample_rate_hz=48_000,
        block_size=2048,
        tones=[(1500, -6)],
    )
    source = IqFftSource(provider, start_worker=False)
    native = []
    rendered = []
    source.on_frame(native.append)
    source.on_render(rendered.append)
    server = WebServer(None, WebConfig(host="127.0.0.1", port=0))
    server.scope_hub.register("iq_fft", source)

    async def receive(ws):
        pending = asyncio.create_task(ws.receive())
        try:
            await await_until(
                pending.done, description="scope WebSocket message delivery"
            )
            return pending.result()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    try:
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        url = f"http://127.0.0.1:{server.port}/api/v1/scope"
        request = {
            "type": "subscribe",
            "sourceId": "iq_fft",
            "receiver": None,
            "view": {"startHz": 14_098_000, "endHz": 14_102_000},
            "width": 64,
            "maxFps": 20,
        }
        async with aiohttp.ClientSession() as client:
            async with (
                client.ws_connect(url) as legacy,
                client.ws_connect(url) as extended,
            ):
                await legacy.send_json(request)
                await extended.send_json(
                    {
                        **request,
                        "features": ["ext", "unknown-future-feature"],
                        "unknownSubscribeKey": {"ignored": True},
                    }
                )
                for ws in (legacy, extended):
                    message = await receive(ws)
                    assert message.type is aiohttp.WSMsgType.TEXT, message
                    assert message.json()["type"] == "granted", message.data

                # Tick 1 delivers twice: a waiting client reads the canonical
                # line (seq 1) before the loop runs the render (seq 2), which
                # then takes the next pacer slot. On tick 2 the canonical line
                # (seq 3) is not delivered and the render takes seq 4.
                for tick in (1, 2):
                    await virtual_clock.elapse(0.1)
                    provider.pump(1)
                    source.producer.process_pending()
                    assert len(rendered) == tick
                    assert len(native) == tick
                    deliveries = (
                        ((1, native[0], False), (2, rendered[0].frame, True))
                        if tick == 1
                        else ((4, rendered[1].frame, True),)
                    )
                    for seq, line, is_render in deliveries:
                        if seq == 2:
                            await virtual_clock.elapse(0.05)
                        old_message = await receive(legacy)
                        new_message = await receive(extended)
                        assert old_message.type is aiohttp.WSMsgType.BINARY, old_message
                        assert new_message.type is aiohttp.WSMsgType.BINARY, new_message
                        old_wire = old_message.data
                        new_wire = new_message.data
                        old_frame = REFERENCE_DECODE(old_wire)
                        new_frame = REFERENCE_DECODE(new_wire)
                        assert old_wire[2] == 0x02
                        assert new_wire[2] == 0x0A
                        assert "levels" not in old_frame
                        assert line.level_max == 160
                        assert new_frame["levels"] == {
                            "level_max": 160,
                            "db_floor": pytest.approx(line.db_floor),
                            "db_per_step": pytest.approx(line.db_per_pixel),
                        }
                        assert new_frame["seq"] == seq
                        assert new_frame["source"] == new_frame["source_id"] == "iq_fft"
                        assert new_frame["width"] == 64
                        assert new_frame["pixels"] is not None
                        assert len(new_frame["pixels"]) == 64
                        if is_render:
                            assert line.pixels is not None
                            assert new_frame["pixels"] == list(line.pixels)
                        assert any(new_frame["pixels"])
                        assert old_frame == {
                            key: value
                            for key, value in new_frame.items()
                            if key != "levels"
                        }
                        assert len(old_wire) == 56 + len("iq_fft") + 64
                        assert old_wire == encode_scope_frame_v2(
                            replace(decode_scope_frame_v2(new_wire), levels=None)
                        )
    finally:
        await server.stop()
    assert not provider.is_open
    assert not source.active


@pytest.mark.parametrize("kind", ["iq_fft", "upper", "lower", "both"])
@pytest.mark.timeout(10)
async def test_real_fft_source_levels_reach_only_ext_subscriptions(
    kind, virtual_clock, monkeypatch
):
    monkeypatch.setattr(fft_scope, "time", SimpleNamespace(monotonic=virtual_clock))
    await virtual_clock.elapse(1)
    view = View(14_098_000, 14_102_000)
    if kind == "iq_fft":
        provider = FakeIqSource(
            center_freq_hz=14_100_000,
            sample_rate_hz=48_000,
            tones=[(1500, -6)],
        )
        source = IqFftSource(provider, start_worker=False)
    else:
        low, high = {
            "upper": (300, 2700),
            "lower": (-2700, -300),
            "both": (-1800, 1800),
        }[kind]
        tap = Tap()
        source = AudioFftSource(tap, lambda: AudioPassband(14_100_000, low, high, kind))
    native = []
    source.on_frame(native.append)
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    hub.register(source.kind, source)
    request = Subscription(source.kind, None, view, 64, 20)
    legacy = await hub.subscribe(request)
    extended = None
    try:
        extended = await hub.subscribe(replace(request, features=("ext",)))
        if kind == "iq_fft":
            provider.pump(1)
            source.producer.process_pending()
        else:
            samples = np.sin(2 * np.pi * 1500 * np.arange(4096) / 48000)
            assert tap.callback is not None
            tap.callback((samples * 16000).astype("<i2").tobytes())
        old_wire = await legacy.receive()
        new_wire = await extended.receive()
        old_frame = REFERENCE_DECODE(old_wire)
        new_frame = REFERENCE_DECODE(new_wire)
        assert len(native) == 1
        assert native[0].level_max == 160
        assert "levels" not in old_frame
        assert old_wire[2] == 2
        assert new_wire[2] == 10
        assert new_frame["levels"] == {
            "level_max": 160,
            "db_floor": pytest.approx(native[0].db_floor),
            "db_per_step": pytest.approx(native[0].db_per_pixel),
        }
        assert new_frame["pixels"] is not None
        # MOR-5865: an audio frame's extension area carries its own axis too.
        axis = decode_scope_frame_v2(new_wire).audio_axis
        if kind == "iq_fft":
            assert axis is None and "audio_axis" not in new_frame
        else:
            assert axis is not None
            assert new_frame["audio_axis"] == {
                "carrier_hz": axis.carrier_hz,
                "lower": axis.lower,
            }
            assert old_frame == {
                k: v for k, v in new_frame.items() if k not in ("levels", "audio_axis")
            }
        assert old_wire == encode_scope_frame_v2(
            replace(decode_scope_frame_v2(new_wire), levels=None, audio_axis=None)
        )
    finally:
        if extended is not None:
            await extended.close()
        await legacy.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize("model", ["ic7610", "ic7300", "g7250"])
async def test_real_radio_source_keeps_relative_wire_bytes_with_ext(
    virtual_clock, model
):
    source = RadioScopeSource(resolve_radio_profile(model=model), Writer())
    assert source.capabilities().resolution == "fixed"
    assert not isinstance(source, ViewRenderingSource)
    native = []
    source.on_frame(native.append)
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    hub.register("radio", source)
    request = Subscription("radio", 0, View(14_090_000, 14_110_000), 64, 20)
    legacy = await hub.subscribe(request)
    extended = None
    try:
        extended = await hub.subscribe(replace(request, features=("ext",)))
        source.feed_frame(
            ScopeFrame(0, 0, 14_090_000, 14_110_000, bytes(range(160)), False)
        )
        old_wire = await legacy.receive()
        new_wire = await extended.receive()
        assert len(native) == 1 and native[0].level_max is None
        assert old_wire == new_wire
        assert "levels" not in REFERENCE_DECODE(new_wire)
    finally:
        if extended is not None:
            await extended.close()
        await legacy.close()


class Source:
    kind = "audio_fft"

    def capabilities(self):
        return SourceCapabilities((None,), ("fixed",), (), 4, 30, "native")

    def resolve_view(self, view, receiver=None):
        return view

    def coverage_for(self, view, receiver=None):
        return Coverage(0, 4)

    async def set_view(self, view, receiver=None, *, apply_width=True):
        return GrantedView(view, self.coverage_for(view, receiver))

    async def start(self):
        pass

    async def stop(self, *, release=True):
        pass

    def on_frame(self, callback):
        self.emit = callback
        return lambda: None


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_levels_are_negotiated_per_subscription(virtual_clock):
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    source = Source()
    hub.register("audio_fft", source)
    request = Subscription("audio_fft", None, View(0, 4), 4, 10)
    legacy = await hub.subscribe(request)
    extended = await hub.subscribe(replace(request, features=("ext",)))
    source.emit(
        NativeFrame(
            None,
            Coverage(0, 4),
            bytes(4),
            db_per_pixel=0.5,
            db_floor=-120,
            level_max=160,
        )
    )
    old_frame = decode_scope_frame_v2(await legacy.receive())
    new_frame = decode_scope_frame_v2(await extended.receive())
    assert old_frame.levels is None
    assert new_frame.levels.level_max == 160
    assert new_frame.device_id is None
    await legacy.close()
    await extended.close()

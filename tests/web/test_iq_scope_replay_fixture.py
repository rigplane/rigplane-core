"""IQ zoom/levels replay for SpectrumPanel, recorded through HTTP and WS.

Regenerate with RIGPLANE_UPDATE_IQ_SCOPE_REPLAY=1.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import aiohttp
import pytest

from rigplane.scope.models import FollowView, Subscription
from rigplane.sdr.fake import FakeIqSource
from rigplane.web.protocol import (
    decode_scope_frame_v2,
    encode_scope_subscription,
)
from rigplane_testkit.scope_golden import scope_golden_document

from .test_iq_scope_wiring import make_server

FIXTURES = Path(__file__).parents[1] / "fixtures" / "scope-iq-replay"
DOCUMENT = FIXTURES / "zoom-levels.json"
FRAME = FIXTURES / "zoom-levels.bin"
TUNED_HZ = 14_100_000


def _subscribe(span_hz: int) -> dict:
    return json.loads(
        encode_scope_subscription(
            Subscription(
                "iq_fft",
                None,
                FollowView("vfo", span_hz),
                200,
                20,
                features=("ext",),
            )
        )
    )


@pytest.mark.timeout(10)
async def test_iq_zoom_levels_fixture_is_what_the_real_server_sends() -> None:
    provider = FakeIqSource(
        sample_rate_hz=48_000,
        tones=((6000, -6),),
        noise_floor_dbfs=-100,
        block_size=8192,
    )
    server = make_server(provider, port=0)
    config = server._config.sdr_config
    assert config is not None
    server._config = replace(
        server._config,
        sdr_config=replace(config, freq_offset_hz=0),
        iq_source=None,
    )
    server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    source._start_worker = False
    initial_subscribe = _subscribe(100_000)
    subscribe = _subscribe(50_000)
    await server.start()
    try:
        port = server._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{url}/api/v1/capabilities") as response:
                assert response.status == 200
                capabilities = await response.json()
            # Keep the actual endpoint's scope fragment, including negotiation.
            scope_capabilities = {
                key: capabilities[key]
                for key in (
                    "scopeSource",
                    "scopeSources",
                    "scopeDefaultSourceId",
                    "scopeFeatures",
                    "scopeSourceCaps",
                    "span_choices_hz",
                    "scopeConfig",
                    "sdrAvailable",
                )
            }
            assert scope_capabilities["scopeDefaultSourceId"] == "iq_fft"
            assert "ext" in scope_capabilities["scopeFeatures"]
            async with client.ws_connect(f"{url}/api/v1/scope") as ws:
                await ws.send_json(initial_subscribe)
                first = await ws.receive(timeout=5)
                assert first.type == aiohttp.WSMsgType.TEXT, first
                initial_grant = json.loads(first.data)
                assert initial_grant["type"] == "granted"
                await ws.send_json(subscribe)
                reply = await ws.receive(timeout=5)
                assert reply.type == aiohttp.WSMsgType.TEXT, reply
                messages = [json.loads(reply.data)]
                assert messages[0]["type"] == "granted"
                provider.pump(1)
                source.producer.process_pending()
                while True:
                    message = await ws.receive(timeout=5)
                    if message.type == aiohttp.WSMsgType.BINARY:
                        wire = bytes(message.data)
                        break
                    assert message.type == aiohttp.WSMsgType.TEXT, message
                    messages.append(json.loads(message.data))
                decoded = decode_scope_frame_v2(wire)
                assert decoded.source_id == "iq_fft"
                assert decoded.levels is not None and decoded.pixels
                assert wire[2] & 0x08
                grant = messages[-1]
                assert grant["type"] == "granted"
                assert grant["view"] == {
                    "startHz": decoded.view_start_hz,
                    "endHz": decoded.view_end_hz,
                }
                document = {
                    "tunedHz": TUNED_HZ,
                    "capabilities": scope_capabilities,
                    "initialSubscribe": initial_subscribe,
                    "initialGrant": initial_grant,
                    "subscribe": subscribe,
                    "messages": messages,
                    "frame": scope_golden_document(decoded),
                }
    finally:
        await server.stop()
    assert not provider.is_open and not source.active
    if os.environ.get("RIGPLANE_UPDATE_IQ_SCOPE_REPLAY") == "1":
        FIXTURES.mkdir(parents=True, exist_ok=True)
        DOCUMENT.write_text(json.dumps(document, indent=2, allow_nan=False) + "\n")
        FRAME.write_bytes(wire)
        return
    assert document == json.loads(DOCUMENT.read_text())
    assert wire == FRAME.read_bytes()

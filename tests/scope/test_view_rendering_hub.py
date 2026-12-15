import asyncio
import logging
from dataclasses import replace

import aiohttp
import pytest

from rigplane.backends.ic7300.serial import Ic7300SerialRadio
from rigplane.core.types import AudioCodec
from rigplane.scope.hub import ScopeHub
from rigplane.scope.models import (
    Coverage,
    FollowView,
    RenderRequest,
    ScopeLevels,
    ScopeTarget,
    ScopeWireFrame,
    Subscription,
    View,
)
from rigplane.web.protocol import (
    decode_scope_frame_v2,
    decode_scope_granted,
    encode_scope_frame_v2,
    encode_scope_subscription,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.scope_source import FakeViewRenderingSource


REQUEST = Subscription("test", None, FollowView("vfo", 100), 8, 60)
pytestmark = pytest.mark.timeout(10)


async def test_distinct_render_requests_share_one_encode_each(virtual_clock):
    frames: list[ScopeWireFrame] = []

    def encode(frame: ScopeWireFrame) -> bytes:
        frames.append(frame)
        return encode_scope_frame_v2(frame)

    hub = ScopeHub(encoder=encode)
    source = FakeViewRenderingSource()
    hub.register("test", source)

    first, second, other = [
        await hub.subscribe(request)
        for request in (REQUEST, REQUEST, replace(REQUEST, view=View(300, 400)))
    ]
    paused = await hub.subscribe(replace(REQUEST, width=10, max_fps=0))
    native = await hub.subscribe(ScopeTarget("test", None))
    expected = (RenderRequest(REQUEST.view, 8), RenderRequest(View(300, 400), 8))
    assert set(source.requests[-1]) == set(expected)
    assert len(source.requests[-1]) == 2
    assert first.granted.width == 8
    assert first.granted.max_fps == 30

    rendered = [source.render(request) for request in expected]
    await virtual_clock.elapse(0)
    assert len(frames) == 2
    grant, first_wire = await first.receive_delivery()
    assert first_wire is await second.receive()
    assert grant.view == rendered[0].view
    assert grant.coverage == rendered[0].frame.coverage
    for wire, item in zip((first_wire, await other.receive()), rendered, strict=True):
        decoded = decode_scope_frame_v2(wire)
        assert decoded.pixels == item.frame.pixels
        assert decoded.view_start_hz == item.view.start_hz
        assert decoded.coverage_start_hz == item.frame.coverage.start_hz
        assert decoded.levels is None
    assert frames[0].pixels != frames[1].pixels

    source.emit_native()
    assert (await native.receive()).frame.pixels == bytes([7]) * 4
    assert len(frames) == 2
    for sub in (first, second, other):
        await sub.close()
    assert source.requests[-1] == ()
    await paused.close()
    await native.close()
    assert source.render_callbacks == []


async def _receive_frame(ws: aiohttp.ClientWebSocketResponse) -> ScopeWireFrame:
    return decode_scope_frame_v2(await ws.receive_bytes(timeout=2))


async def test_websockets_deliver_rendered_views_and_recover_after_retune():
    server = WebServer(
        Ic7300SerialRadio(device="/dev/null", audio_codec=AudioCodec.OPUS_1CH),
        WebConfig(host="127.0.0.1", port=0),
    )
    source = FakeViewRenderingSource()
    server.scope_hub.register("iq_fft", source)
    request = replace(
        REQUEST, source_id="iq_fft", view=View(200, 300), features=("ext",)
    )
    server._server = await asyncio.start_server(server._accept_client, "127.0.0.1", 0)
    try:
        assert server._server is not None
        port = server._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/api/v1"
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{url}/capabilities") as response:
                assert response.status == 200
                capabilities = await response.json()
            assert "ext" in capabilities["scopeFeatures"]
            assert capabilities["scopeSourceCaps"]["iq_fft"] == {
                "resolution": "view",
                "spanChoicesHz": [],
                "minSpanHz": 10,
                "maxSpanHz": 1000,
                "maxFps": 30,
            }
            async with (
                client.ws_connect(f"{url}/scope") as extended,
                client.ws_connect(f"{url}/scope") as legacy,
            ):
                for ws, sub in (
                    (extended, request),
                    (legacy, replace(request, features=())),
                ):
                    await ws.send_str(encode_scope_subscription(sub))
                    grant = decode_scope_granted(await ws.receive_str(timeout=2))
                    assert (grant.width, grant.max_fps) == (8, 30)
                    assert grant.view == request.view

                source.emit_native()
                for ws in (extended, legacy):
                    assert (await _receive_frame(ws)).pixels == bytes([7]) * 8

                previous = RenderRequest(request.view, 8)
                rendered = await asyncio.to_thread(source.render, previous)
                levels = ScopeLevels(128, -100, 0.5)
                peers = ((extended, levels), (legacy, None))
                for ws, expected_levels in peers:
                    frame = await _receive_frame(ws)
                    assert (
                        frame.pixels is not None
                        and frame.pixels == rendered.frame.pixels
                    )
                    assert frame.levels == expected_levels
                    assert (frame.view_start_hz, frame.view_end_hz) == (
                        rendered.view.start_hz,
                        rendered.view.end_hz,
                    )

                source.coverage = Coverage(1100, 2100)
                source.emit_native()
                source.render(previous)
                for ws, expected_levels in peers:
                    blank = await _receive_frame(ws)
                    assert (blank.view_start_hz, blank.view_end_hz) == (
                        rendered.view.start_hz,
                        rendered.view.end_hz,
                    )
                    assert (
                        blank.coverage_start_hz
                        == blank.coverage_end_hz
                        == blank.view_start_hz
                    )
                    assert blank.width == 8 and blank.pixels is None
                    assert blank.levels == expected_levels

                source.coverage = Coverage(251, 1000)
                recovered = source.render(previous)
                for ws, expected_levels in peers:
                    frame = await _receive_frame(ws)
                    assert (
                        frame.pixels is not None
                        and frame.pixels == recovered.frame.pixels
                    )
                    assert (frame.coverage_start_hz, frame.coverage_end_hz) == (
                        251,
                        recovered.view.end_hz,
                    )
                    assert frame.levels == expected_levels

                stepped = replace(request, width=6, max_fps=10)
                await extended.send_str(encode_scope_subscription(stepped))
                grant = decode_scope_granted(await extended.receive_str(timeout=2))
                assert (grant.width, grant.max_fps) == (6, 10)
                resized = RenderRequest(request.view, 6)
                assert set(source.requests[-1]) == {previous, resized}
                old_width = source.render(previous)
                assert (await _receive_frame(legacy)).pixels == old_width.frame.pixels
                source.emit_native()
                fallback = await _receive_frame(extended)
                assert fallback.pixels == bytes([0, 0, 0, 7, 7, 7])
                assert fallback.width == 6 and fallback.levels is None
                rendered = source.render(resized)
                frame = await _receive_frame(extended)
                assert frame.width == 6 and frame.pixels == rendered.frame.pixels
                assert frame.levels == levels
    finally:
        await server.stop()


async def test_observed_width_regrant_updates_render_demand(virtual_clock):
    source = FakeViewRenderingSource(resolution="fixed")
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    hub.register("test", source)
    client = await hub.subscribe(REQUEST)
    assert source.requests[-1] == (RenderRequest(REQUEST.view, 4),)
    source.render(source.requests[-1][0])
    await virtual_clock.elapse(0)
    assert decode_scope_frame_v2(await client.receive()).width == 4

    source.emit_native(width=2)
    assert source.requests[-1] == (RenderRequest(REQUEST.view, 2),)
    await virtual_clock.elapse(0.1)
    assert decode_scope_frame_v2(await client.receive()).pixels == bytes([7]) * 2
    await client.close()


async def test_set_renders_error_resumes_canonical_delivery(caplog, virtual_clock):
    source = FakeViewRenderingSource()
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    hub.register("test", source)
    pinned = View(200, 300)
    client = await hub.subscribe(replace(REQUEST, view=pinned))
    render_request = source.requests[-1][0]
    source.render(render_request)
    await virtual_clock.elapse(0)
    assert decode_scope_frame_v2(await client.receive()).pixels != bytes([7]) * 8

    source.fail_renders = True
    second = await hub.subscribe(replace(REQUEST, view=View(300, 400)))
    assert (
        "rigplane.scope.hub",
        logging.WARNING,
        "Scope source test set_renders failed: render plans unavailable",
    ) in caplog.record_tuples
    source.render(render_request)
    source.emit_native()
    await virtual_clock.elapse(0.1)
    fallback = decode_scope_frame_v2(await client.receive())
    assert fallback.pixels == bytes([7]) * 8
    assert (fallback.view_start_hz, fallback.view_end_hz) == (200, 300)
    assert decode_scope_frame_v2(await second.receive()).pixels == bytes([7]) * 8
    source.fail_renders = False
    await second.close()
    rendered = source.render(render_request)
    await virtual_clock.elapse(0.1)
    assert decode_scope_frame_v2(await client.receive()).pixels == rendered.frame.pixels
    await client.close()


async def test_restart_restores_canonical_fallback_and_reissues_requests(virtual_clock):
    source = FakeViewRenderingSource()
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    hub.register("test", source)
    client = await hub.subscribe(REQUEST)
    render_request = source.requests[-1][0]
    rendered = source.render(render_request)
    await virtual_clock.elapse(0)
    assert decode_scope_frame_v2(await client.receive()).pixels == rendered.frame.pixels
    old_callback = source.render_callbacks[0]

    await hub.restart("test", lambda: None)
    assert source.requests == [(render_request,), (render_request,)]
    old_callback(rendered)
    source.emit_native()
    await virtual_clock.elapse(0)
    assert decode_scope_frame_v2(await client.receive()).pixels == bytes([7]) * 8
    await client.close()

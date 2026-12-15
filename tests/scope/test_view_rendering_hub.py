import logging
import threading
from dataclasses import replace

import pytest

from rigplane.scope.hub import ScopeHub
from rigplane.scope.models import (
    FollowView,
    RenderRequest,
    ScopeLevels,
    ScopeTarget,
    ScopeWireFrame,
    Subscription,
    View,
)
from rigplane.web.handlers.scope import ScopeHandler, scope_source_caps
from rigplane.web.protocol import (
    ScopeSourceCaps,
    decode_scope_frame_v2,
    decode_scope_granted,
    encode_scope_frame_v2,
    encode_scope_subscription,
)
from rigplane.web.server import WebServer
from rigplane_testkit.scope_source import FakeViewRenderingSource

from tests.web.test_scope_hub_channel import Socket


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
    assert scope_source_caps(hub)["test"] == ScopeSourceCaps(
        resolution="view", spanChoicesHz=[], minSpanHz=10, maxSpanHz=1000, maxFps=30
    )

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


async def test_resubscribe_regrants_width_and_restores_fallback(virtual_clock):
    server = WebServer(None)
    source = FakeViewRenderingSource()
    server.scope_hub.register("test", source)
    ws = Socket()
    handler = ScopeHandler(ws, server)
    target = ScopeTarget("test", None)
    request = replace(REQUEST, features=("ext",))
    try:
        await handler._handle_control(encode_scope_subscription(request))
        assert decode_scope_granted(ws.text[-1]).width == 8
        source.emit_native()
        await virtual_clock.elapse(0)
        assert decode_scope_frame_v2(ws.binary[-1]).pixels == bytes([7]) * 8

        previous = RenderRequest(request.view, 8)
        thread = threading.Thread(target=source.render, args=(previous,))
        thread.start()
        thread.join()
        await virtual_clock.elapse(0.1)
        assert decode_scope_frame_v2(ws.binary[-1]).levels == ScopeLevels(
            128, -100, 0.5
        )
        count = len(ws.binary)
        source.emit_native()
        await virtual_clock.elapse(0.1)
        assert len(ws.binary) == count

        stepped = replace(request, width=6, max_fps=10)
        await handler._handle_control(encode_scope_subscription(stepped))
        grant = decode_scope_granted(ws.text[-1])
        assert grant.width == 6 and grant.max_fps == 10
        assert source.requests[-1] == (RenderRequest(stepped.view, 6),)
        source.render(previous)
        source.emit_native()
        await virtual_clock.elapse(0.1)
        assert len(ws.binary) == count + 1
        assert decode_scope_frame_v2(ws.binary[-1]).pixels == bytes([7]) * 6
    finally:
        await handler._unsubscribe(target)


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

"""Scratch probe for MOR-6387; never committed."""
import asyncio
import json

import pytest

from rigplane.web.handlers.audio import AudioHandler
from rigplane.web.transport import webrtc_session
from test_webrtc_attach_path import (  # noqa: F401
    _TX_START, _acquire_session, _attach_audio_pair, _attach_and_serve_audio_rx,
    _attach_text, _ChannelSetPeer, _consumer, _frame, _http_post, _keep_peer_alive,
    _open_audio_pair, _registered, _rx_start_text, _stand_up_stack,
    _tear_down_stack, _webrtc,
)


@pytest.fixture(params=["local", "remote"])
async def ctx(request, tmp_path):
    stack = await _stand_up_stack(tmp_path, audio=True)
    peer = _ChannelSetPeer()
    done = asyncio.Event()
    ka = None
    try:
        assert stack.web._controller.mode == "local"
        if request.param == "remote":
            status, _ = await _http_post(
                stack.web.port, "/api/v1/controller/mode", {"mode": "remote"})
            assert status == 200
        await peer.connect(stack.web, ("control", "audio"))
        key = await _acquire_session(stack.web.port)
        peer.send_text("control", _attach_text("control", key))
        await _frame(peer, "control", "hello")
        ka = asyncio.create_task(_keep_peer_alive(peer, done))
        yield request.param, stack, peer, key
    finally:
        done.set()
        if ka is not None:
            await ka
        await peer.close()
        await _tear_down_stack(stack)


def check(mode, reply, stack):
    if mode == "local":
        assert reply["type"] == "audio_tx_format", reply
        assert stack.web._controller._audio is None
    else:
        assert reply.get("message") == "controller_audio_busy", reply


@_webrtc
async def test_case1_slow_teardown(ctx, monkeypatch):
    mode, stack, peer, key = ctx
    monkeypatch.setattr(webrtc_session, "_AUDIO_SUPERSESSION_TIMEOUT_S", 0.2)
    gate = asyncio.Event()
    real = AudioHandler._stop_rx
    first = []

    async def slow(self):
        if not first:
            first.append(self)
            await gate.wait()
        await real(self)

    await _attach_and_serve_audio_rx(peer, key, client_id="w1")
    old = _consumer(peer)
    old.text.send(_TX_START)
    assert (await old.reply())["type"] == "audio_tx_format"
    monkeypatch.setattr(AudioHandler, "_stop_rx", slow)
    try:
        await _open_audio_pair(peer)
        await _attach_audio_pair(peer, key)
        new = _consumer(peer)
        new.text.send(_rx_start_text("w2"))
        assert (await new.reply())["type"] == "audio_format"
        assert first
        new.text.send(_TX_START)
        check(mode, await new.reply(), stack)
    finally:
        gate.set()


@_webrtc
async def test_case2_tx_only_window_then_bridge(ctx):
    mode, stack, peer, key = ctx
    await _attach_audio_pair(peer, key)
    window = _consumer(peer)
    window.text.send(_TX_START)
    assert (await window.reply())["type"] == "audio_tx_format"
    await _open_audio_pair(peer)
    await _attach_and_serve_audio_rx(peer, key)
    bridge = _consumer(peer)
    assert _registered(stack, "audio") == 2
    bridge.text.send(_TX_START)
    check(mode, await bridge.reply(), stack)


@_webrtc
async def test_case3_idle_attachments(ctx):
    mode, stack, peer, key = ctx
    await _attach_audio_pair(peer, key)
    for _ in range(3):
        await _open_audio_pair(peer)
        await _attach_audio_pair(peer, key)
    assert _registered(stack, "audio") == 4
    assert not stack.web._audio_broadcaster._clients
    assert stack.web._controller._audio is None
    last = _consumer(peer)
    last.text.send(_rx_start_text("w"))
    assert (await last.reply())["type"] == "audio_format"
    last.text.send(_TX_START)
    assert (await last.reply())["type"] == "audio_tx_format"
    # the normal product exit: the companion closes the pair
    last.close()
    for _ in range(100):
        if _registered(stack, "audio") == 3:
            break
        await asyncio.sleep(0.05)
    assert _registered(stack, "audio") == 3

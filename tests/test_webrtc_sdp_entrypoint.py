"""Lab harness for the gated WebRTC SDP-exchange entrypoint (MOR-307 / A2.3).

Drives the *HTTP* entrypoint (``WebServer._handle_webrtc_offer`` /
``_handle_webrtc_ice``) rather than the transport helpers directly. A real
browser-side ``RTCPeerConnection`` plays the offerer: it creates the three
DataChannels (control/scope/audio) exactly as production, POSTs its SDP offer
through the entrypoint, applies the returned answer, and we assert that all
three channels negotiate into the unchanged handlers (the A2.1 + A2.2 wiring).

Gate semantics are also asserted without aiortc-dependence: the route is
cleanly unavailable when ``WebConfig.webrtc_enabled`` is off OR the ``[webrtc]``
extra is missing.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any
from unittest.mock import patch

import pytest

from _perf_helpers import fast_connect
from testkit.ic7610_fakes import ic7610_lan_fake

from rigplane.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.transport.webrtc import webrtc_available
from rigplane.ws import WS_OP_BINARY


class _FakeWriter:
    """Minimal ``StreamWriter`` stand-in capturing the HTTP response bytes."""

    def __init__(self) -> None:
        self.buffer = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def get_extra_info(self, *_a: Any, **_k: Any) -> tuple[str, int]:
        return ("127.0.0.1", 0)


def _parse_response(writer: _FakeWriter) -> tuple[int, dict[str, Any]]:
    """Split a captured response into (status_code, json_body)."""
    head, _, body = writer.buffer.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode()
    # "HTTP/1.1 <code> <reason>"
    code = int(status_line.split(" ", 2)[1])
    payload = json.loads(body.decode()) if body else {}
    return code, payload


# --------------------------------------------------------------------------
# Gate semantics (no aiortc dependency — these run in every environment).
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_offer_unavailable_when_gate_off() -> None:
    """Default-OFF: the entrypoint reports unavailable, no crash."""
    server = WebServer(None, WebConfig())  # webrtc_enabled defaults to False
    writer = _FakeWriter()
    await server._handle_webrtc_offer(writer, {"content-length": "10"}, None)
    code, body = _parse_response(writer)
    assert code == 503
    assert body["code"] == "webrtc_unavailable"


@pytest.mark.asyncio
async def test_ice_unavailable_when_gate_off() -> None:
    """ICE trickle endpoint is also gated off by default."""
    server = WebServer(None, WebConfig())
    writer = _FakeWriter()
    await server._handle_webrtc_ice(writer, {"content-length": "10"}, None)
    code, body = _parse_response(writer)
    assert code == 503
    assert body["code"] == "webrtc_unavailable"


@pytest.mark.asyncio
async def test_close_unavailable_when_gate_off() -> None:
    """The close endpoint is gated off by default, like its siblings."""
    server = WebServer(None, WebConfig())
    writer = _FakeWriter()
    await server._handle_webrtc_close(writer, {"content-length": "10"}, None)
    code, body = _parse_response(writer)
    assert code == 503
    assert body["code"] == "webrtc_unavailable"


@pytest.mark.asyncio
async def test_offer_unavailable_when_extra_missing() -> None:
    """Gate on but aiortc absent → still cleanly unavailable.

    Patches ``webrtc_available`` to ``False`` (the pattern
    ``tests/test_webrtc_signaling.py`` already uses for ``_serve_info`` /
    ``_serve_capabilities``) rather than skipping when the real extra is
    installed, so this branch of ``_handle_webrtc_offer`` stays covered in
    an ``--all-extras`` environment (MOR-1978).
    """
    with patch("rigplane.web.server.webrtc_available", return_value=False):
        server = WebServer(None, WebConfig(webrtc_enabled=True))
        writer = _FakeWriter()
        await server._handle_webrtc_offer(writer, {"content-length": "10"}, None)
        code, body = _parse_response(writer)
    assert code == 503
    assert body["code"] == "webrtc_unavailable"


# --------------------------------------------------------------------------
# End-to-end lab session through the HTTP entrypoint (requires [webrtc]).
# --------------------------------------------------------------------------

_webrtc = pytest.mark.skipif(
    not webrtc_available(), reason="aiortc extra not installed"
)


async def _post_offer(server: WebServer, client_pc: Any) -> tuple[int, dict[str, Any]]:
    """Create an offer on ``client_pc`` and drive it through the entrypoint."""
    offer = await client_pc.createOffer()
    await client_pc.setLocalDescription(offer)
    body = json.dumps(
        {"sdp": client_pc.localDescription.sdp, "type": client_pc.localDescription.type}
    ).encode()

    # Feed the body through a fake reader keyed by content-length.
    reader = asyncio.StreamReader()
    reader.feed_data(body)
    reader.feed_eof()
    writer = _FakeWriter()
    await server._handle_webrtc_offer(
        writer, {"content-length": str(len(body))}, reader
    )
    return _parse_response(writer)


@pytest.mark.asyncio
@_webrtc
async def test_full_session_negotiates_control_scope_audio() -> None:
    """A browser offer with 3 channels negotiates end-to-end via the entrypoint.

    The offerer (browser side) creates control/scope/audio DataChannels using
    the production transport factories, POSTs its offer, applies the answer,
    and we assert: a control ``hello`` arrives (ControlHandler ran), and
    client→server scope + audio frames flow into their handlers' seams.
    """
    from aiortc import RTCPeerConnection, RTCSessionDescription

    from rigplane.web.transport.webrtc import (
        add_audio_channel,
        add_control_channel,
        add_scope_channel,
    )

    # A keyed control channel runs the real ControlHandler, which needs a
    # radio to survive past hello: with radio=None it refuses aloud (no
    # profile identifies the radio) and the primary loss ends the session,
    # refusing the scope/audio attaches. The LAN fake keeps the handler up.
    sim = ic7610_lan_fake(single_owner=True)
    await sim.start()
    radio = IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        timeout=5.0,
        model="IC-7610",
        auto_reconnect=True,
        reconnect_delay=0.2,
        reconnect_max_delay=0.5,
        watchdog_timeout=1.5,
    )
    with fast_connect():
        await radio.connect()
    server = WebServer(radio, WebConfig(webrtc_enabled=True))
    client_pc = RTCPeerConnection()

    # Offerer side opens the K5 channel set via the production factories
    # (scope/audio: the lossy binary channel plus its reliable text pair).
    control_conn = add_control_channel(client_pc)
    scope_conn = add_scope_channel(client_pc)
    audio_conn = add_audio_channel(client_pc)
    client_conn = {"control": control_conn, "scope": scope_conn, "audio": audio_conn}

    control_hello: list[Any] = []

    @control_conn._channel.on("message")  # type: ignore[misc, no-untyped-call]
    def _on_control(message: Any) -> None:
        control_hello.append(message)

    code, body = await _post_offer(server, client_pc)
    assert code == 200
    assert body["status"] == "ok"
    assert body["type"] == "answer"
    session_id = body["sessionId"]
    assert session_id in server._webrtc_sessions.active_session_ids  # type: ignore[union-attr]

    # Apply the server's answer to complete the connection.
    await client_pc.setRemoteDescription(
        RTCSessionDescription(sdp=body["sdp"], type=body["type"])
    )

    # Wait for all client channels (both halves of a pair) to open.
    # A real SCTP/DTLS event over loopback: await it, never sleep the wall clock.
    await await_until(
        lambda: all(c.is_alive() for c in client_conn.values()),
        timeout=10.0,
        description="all three data channels open",
    )

    # Attach every channel through the shared attach path (first text
    # frame). Data channels admit only keyed peers, so acquire a session
    # first. All three attaches go out back to back right after open, as
    # before: each channel must send its attach within 5 s of dispatch,
    # and a hello wait between them would push scope/audio past that
    # window on slow ICE. Control is sent first — scope/audio join as
    # auxiliaries and need the primary in place — then the control
    # channel's handler sends its hello.
    grant = server._controller.acquire("pro")  # noqa: SLF001
    key = grant["controller_key"]
    for label, conn in client_conn.items():
        await conn.send_text(
            json.dumps(
                {
                    "type": "attach",
                    "controller_key": key,
                    "state_delta": 2,
                    "role": "primary" if label == "control" else "auxiliary",
                }
            )
        )
    # control: ControlHandler.run() sends a hello frame to the browser.
    # A real frame over the negotiated session: await it, never sleep the wall clock.
    await await_until(
        lambda: list(control_hello) or None,
        timeout=5.0,
        description="control hello over the negotiated session",
    )
    hello = json.loads(control_hello[0])
    assert hello["type"] == "hello"

    # scope + audio: client→server frames must reach the server-side seam.
    # Neither handler fires an observable for these payloads (ScopeHandler
    # consumes binary via recv() but only acts on text; AudioHandler drops
    # TX audio while TX is idle), so their shared seam is arrival in the
    # server-side connection queue, whatever the handler then does with the
    # frame. Record every queued frame behind the handlers' backs: the
    # handlers are already blocked in recv(), so wrapping recv() itself
    # would miss exactly the frames the pending calls consume.
    manager = server._webrtc_sessions  # type: ignore[union-attr]
    session = manager._sessions[session_id]  # noqa: SLF001
    # All three attaches must be served before the recorders go on: a scope
    # or audio attach still in flight would otherwise miss its recorder.
    await await_until(
        lambda: len(session.controller_owners) >= 3,
        timeout=10.0,
        description="scope and audio attaches served",
    )
    arrived: list[tuple[int, bytes]] = []
    for _server_conn in session.controller_owners:
        _put = _server_conn._queue.put_nowait  # noqa: SLF001

        def _recording_put(item: Any, *, _put: Any = _put) -> None:
            if isinstance(item, tuple):
                arrived.append((item[0], item[1]))
            _put(item)

        _server_conn._queue.put_nowait = _recording_put  # type: ignore[method-assign]  # noqa: SLF001
    await scope_conn.send_binary(b"\xaa\xbb")
    await audio_conn.send_binary(b"\x01\x02\x03\x04")
    # Both exact binary payloads must reach the server-side handler seam:
    # delayed delivery stalls here instead of passing early, and dropped
    # delivery fails the test instead of tearing down unexercised.
    await await_until(
        lambda: (
            (WS_OP_BINARY, b"\xaa\xbb") in arrived
            and (WS_OP_BINARY, b"\x01\x02\x03\x04") in arrived
        ),
        timeout=10.0,
        description="scope and audio binary frames at the server-side seam",
    )
    assert scope_conn.is_alive()
    assert audio_conn.is_alive()

    # Channel config contract still holds on the negotiated session:
    # binary halves lossy, text halves (and control) ordered + reliable.
    assert control_conn._channel.ordered is True
    for conn, label in ((scope_conn, "scope"), (audio_conn, "audio")):
        assert conn._channel.label == label
        assert conn._channel.ordered is False
        assert conn._channel.maxRetransmits == 0
        assert conn._text_channel.label == f"{label}-text"
        assert conn._text_channel.ordered is True
        assert conn._text_channel.maxRetransmits is None

    await server._webrtc_sessions.close_all()  # type: ignore[union-attr]
    await client_pc.close()
    with contextlib.suppress(Exception):
        with fast_connect():
            await asyncio.wait_for(radio.disconnect(), 10.0)
    with contextlib.suppress(Exception):
        await sim.stop()


@pytest.mark.asyncio
@_webrtc
async def test_ice_candidate_accepted_for_known_session() -> None:
    """A trickled ICE candidate for a live session is accepted (200)."""
    from aiortc import RTCPeerConnection

    server = WebServer(None, WebConfig(webrtc_enabled=True))
    client_pc = RTCPeerConnection()
    client_pc.createDataChannel("control", ordered=True)

    code, body = await _post_offer(server, client_pc)
    assert code == 200
    session_id = body["sessionId"]

    ice_body = json.dumps(
        {
            "sessionId": session_id,
            "candidate": {
                "candidate": "candidate:1 1 udp 2130706431 127.0.0.1 50000 typ host",
                "sdpMid": "0",
                "sdpMLineIndex": 0,
            },
        }
    ).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(ice_body)
    reader.feed_eof()
    writer = _FakeWriter()
    await server._handle_webrtc_ice(
        writer, {"content-length": str(len(ice_body))}, reader
    )
    code, body = _parse_response(writer)
    assert code == 200
    assert body["status"] == "ok"

    # End-of-candidates sentinel (empty candidate) is also accepted.
    eoc_body = json.dumps({"sessionId": session_id, "candidate": None}).encode()
    reader2 = asyncio.StreamReader()
    reader2.feed_data(eoc_body)
    reader2.feed_eof()
    writer2 = _FakeWriter()
    await server._handle_webrtc_ice(
        writer2, {"content-length": str(len(eoc_body))}, reader2
    )
    code2, body2 = _parse_response(writer2)
    assert code2 == 200

    await server._webrtc_sessions.close_all()  # type: ignore[union-attr]
    await client_pc.close()


@pytest.mark.asyncio
@_webrtc
async def test_ice_candidate_unknown_session_rejected() -> None:
    """An ICE candidate for an unknown session id is rejected (404)."""
    server = WebServer(None, WebConfig(webrtc_enabled=True))
    ice_body = json.dumps(
        {"sessionId": "deadbeef", "candidate": {"candidate": "x", "sdpMid": "0"}}
    ).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(ice_body)
    reader.feed_eof()
    writer = _FakeWriter()
    await server._handle_webrtc_ice(
        writer, {"content-length": str(len(ice_body))}, reader
    )
    code, body = _parse_response(writer)
    assert code == 404
    assert body["code"] == "ice_error"


@pytest.mark.asyncio
@_webrtc
async def test_offer_missing_sdp_rejected() -> None:
    """Gate on + extra but no SDP field → 400 missing_sdp."""
    server = WebServer(None, WebConfig(webrtc_enabled=True))
    body = json.dumps({"type": "offer"}).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(body)
    reader.feed_eof()
    writer = _FakeWriter()
    await server._handle_webrtc_offer(
        writer, {"content-length": str(len(body))}, reader
    )
    code, payload = _parse_response(writer)
    assert code == 400
    assert payload["code"] == "missing_sdp"

"""The ``api`` data channel: REST over a reliable WebRTC data channel.

A browser that reaches Core only over WebRTC data channels has no HTTP.
The ``api`` label carries the web UI's REST surface (``GET /api/v1/info``,
``POST /api/v1/controller``, ...) through one ordered/reliable data
channel, attached through the SAME ``attach_client_channel`` /
``ClientChannelParams`` path as control/scope/audio. Every request is
served by Core's existing HTTP routing in-process; the channel only
adds an allow-listed, multiplexed framing.

Wire format under test (binary header ``[u8 version][u8 type][u32 id][u8 flags]``):
types 1=REQ_HEAD ``{method,path,query,headers}`` 2=REQ_BODY 3=RES_HEAD
``{status,headers}`` 4=RES_BODY 5=END 6=ERROR ``{code,message}`` 7=CANCEL.

These tests drive REAL aiortc channels (like
``tests/test_webrtc_attach_path.py``) and hand-roll the frames, so the
file is an independent oracle of the wire contract, not a re-read of the
implementation.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.transport.webrtc import webrtc_available
from rigplane.web.transport.webrtc_contract import (
    WebRtcClose,
    WebRtcIceCandidate,
    WebRtcOffer,
)

_webrtc = pytest.mark.skipif(
    not webrtc_available(), reason="aiortc extra not installed"
)

# Wire constants (mirrored from the contract, not imported: this file is
# the independent check).
_API_VERSION = 1
_REQ_HEAD = 1
_REQ_BODY = 2
_RES_HEAD = 3
_RES_BODY = 4
_END = 5
_ERROR = 6
_CANCEL = 7
_HEADER = struct.Struct(">BBIB")
_CHUNK = 16 * 1024


class _ApiError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _frame(msg_type: int, req_id: int, payload: bytes, version: int = 1) -> bytes:
    return _HEADER.pack(version, msg_type, req_id, 0) + payload


def _head(
    method: str,
    path: str,
    query: dict[str, list[str]] | None = None,
    headers: dict[str, str] | None = None,
) -> bytes:
    return json.dumps(
        {"method": method, "path": path, "query": query or {}, "headers": headers or {}}
    ).encode()


@dataclass
class _Response:
    status: int
    headers: dict[str, Any]
    body: bytes


async def _http_raw(
    port: int, method: str, path: str, body: bytes = b""
) -> tuple[int, bytes]:
    """Minimal raw HTTP helper: returns (status, raw body bytes)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        head = (
            f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode() + body
        writer.write(head)
        await writer.drain()
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        status = int(raw.split(b" ", 2)[1])
        rest = await asyncio.wait_for(reader.read(), timeout=10.0)
        return status, rest
    finally:
        writer.close()


class _ApiClient:
    """A browser-side ``api`` peer over a real aiortc RTCDataChannel."""

    def __init__(self) -> None:
        self._pc: Any = None
        self._channel: Any = None
        self._received: asyncio.Queue[Any] = asyncio.Queue()
        self._closed = asyncio.Event()
        self._queues: dict[int, asyncio.Queue[Any]] = {}
        self._pump_task: asyncio.Task[None] | None = None

    async def connect(self, port: int) -> None:
        from aiortc import RTCPeerConnection, RTCSessionDescription

        self._pc = RTCPeerConnection()
        self._channel = self._pc.createDataChannel("api", ordered=True)
        queue = self._received
        closed = self._closed

        @self._channel.on("message")  # type: ignore[misc, no-untyped-call]
        def _on_message(message: Any) -> None:
            queue.put_nowait(message)

        @self._channel.on("close")  # type: ignore[misc, no-untyped-call]
        def _on_close() -> None:
            closed.set()

        offer = await self._pc.createOffer()
        await self._pc.setLocalDescription(offer)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            payload = json.dumps(
                {
                    "sdp": self._pc.localDescription.sdp,
                    "type": self._pc.localDescription.type,
                }
            ).encode()
            writer.write(
                f"POST /api/v1/transport/webrtc/offer HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Content-Type: application/json\r\n"
                "Connection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            assert head.split(b" ", 2)[1] == b"200", head[:200]
            answer = json.loads(await asyncio.wait_for(reader.read(), timeout=10.0))
        finally:
            writer.close()
        await self._pc.setRemoteDescription(
            RTCSessionDescription(sdp=answer["sdp"], type=answer["type"])
        )
        await await_until(
            lambda: self._channel.readyState == "open",
            timeout=15.0,
            description="api data channel open",
        )

    async def attach(self, key: str | None) -> None:
        """Send the attach frame; the api channel answers with no hello."""
        assert self._channel is not None
        self._channel.send(
            json.dumps(
                {
                    "type": "attach",
                    "controller_key": key,
                    "state_delta": 2,
                    "role": "primary",
                }
            )
        )
        # No hello is defined for the api channel; give the server a
        # moment to refuse (a refusal closes the channel).
        await asyncio.sleep(0.5)
        assert not self._closed.is_set(), "api attach refused"
        await self.start_pump()

    def send_raw(self, data: bytes) -> None:
        assert self._channel is not None
        self._channel.send(data)

    async def start_pump(self) -> None:
        """Demultiplex inbound frames by request id (one shared reader)."""
        self._queues = {}
        self._pump_task = asyncio.ensure_future(self._pump())

    async def _pump(self) -> None:
        while True:
            message = await self._received.get()
            assert isinstance(message, bytes), message
            assert len(message) >= _HEADER.size, message
            version, msg_type, req_id, _flags = _HEADER.unpack(message[: _HEADER.size])
            assert version == _API_VERSION, (version, message[:8])
            payload = message[_HEADER.size :]
            queue = self._queues.setdefault(req_id, asyncio.Queue())
            if msg_type == _ERROR:
                obj = json.loads(payload.decode())
                queue.put_nowait(_ApiError(obj["code"], obj.get("message", "")))
            else:
                queue.put_nowait((msg_type, payload))

    async def _next_for(self, req_id: int, timeout: float = 10.0) -> tuple[int, bytes]:
        """Next frame for one request id; a server ERROR raises _ApiError."""
        item = await asyncio.wait_for(
            self._queues.setdefault(req_id, asyncio.Queue()).get(), timeout
        )
        if isinstance(item, _ApiError):
            raise item
        return item

    async def request(
        self,
        req_id: int,
        method: str,
        path: str,
        query: dict[str, list[str]] | None = None,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> _Response:
        """One full request: HEAD [+BODY chunks] + END, collect to END."""
        assert self._pump_task is not None, "start_pump first"
        self.send_raw(_frame(_REQ_HEAD, req_id, _head(method, path, query, headers)))
        for off in range(0, len(body), _CHUNK):
            self.send_raw(_frame(_REQ_BODY, req_id, body[off : off + _CHUNK]))
        self.send_raw(_frame(_END, req_id, b""))
        status = 0
        resp_headers: dict[str, Any] = {}
        chunks: list[bytes] = []
        while True:
            msg_type, payload = await self._next_for(req_id)
            if msg_type == _RES_HEAD:
                obj = json.loads(payload.decode())
                status, resp_headers = obj["status"], obj["headers"]
            elif msg_type == _RES_BODY:
                assert 0 < len(payload) <= _CHUNK, len(payload)
                chunks.append(payload)
            elif msg_type == _END:
                return _Response(status, resp_headers, b"".join(chunks))
            else:  # pragma: no cover - server must not emit anything else here
                raise AssertionError(f"unexpected frame type {msg_type}")

    async def expect_error(self, req_id: int, code: str, timeout: float = 10.0) -> str:
        """The next frame for req_id must be ERROR with this code."""
        try:
            await self._next_for(req_id, timeout)
        except _ApiError as exc:
            assert exc.code == code, (exc.code, exc.message)
            return exc.message
        raise AssertionError(f"expected ERROR {code} for request {req_id}")

    async def close(self) -> None:
        if self._pump_task is not None:
            self._pump_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._pump_task
        if self._channel is not None:
            with contextlib.suppress(Exception):
                self._channel.close()
        if self._pc is not None:
            with contextlib.suppress(Exception):
                await self._pc.close()


async def _stand_up_light() -> WebServer:
    server = WebServer(
        None,
        WebConfig(host="127.0.0.1", port=0, discovery=False, webrtc_enabled=True),
    )
    await server.start()
    return server


async def _tear_down(server: WebServer, *clients: _ApiClient) -> None:
    for client in clients:
        with contextlib.suppress(Exception):
            await client.close()
    with contextlib.suppress(Exception):
        await server._webrtc_sessions.close_all()  # noqa: SLF001
    with contextlib.suppress(Exception):
        await server.stop()


# ---------------------------------------------------------------------------
# Happy paths: keyless attach, parsed-JSON info parity (wsClients
# normalised, not byte-identical), byte-identical capabilities parity,
# acquire -> control.
# ---------------------------------------------------------------------------


@_webrtc
async def test_api_info_matches_http_parsed_json() -> None:
    """GET /info over api matches HTTP as parsed JSON (wsClients masked)."""
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        resp = await client.request(1, "GET", "/api/v1/info")
        assert resp.status == 200, resp.body[:200]
        http_status, http_body = await _http_raw(server.port, "GET", "/api/v1/info")
        assert http_status == 200, http_status
        api_obj = json.loads(resp.body.decode())
        http_obj = json.loads(http_body.decode())
        # `connection.wsClients` counts live TCP-connection tasks: the HTTP
        # probe always sees its own connection while the data-channel
        # request holds none. It varies HTTP-vs-HTTP too, so it is masked
        # here, not a fidelity gap; everything else must match exactly.
        for obj in (api_obj, http_obj):
            assert isinstance(obj["connection"]["wsClients"], int)
            obj["connection"]["wsClients"] = -1
        assert api_obj == http_obj
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_acquire_grant_keys_control_channel(tmp_path: Path) -> None:
    """End-to-end: keyless api -> POST /controller grant -> control hello."""
    from test_webrtc_attach_path import (  # noqa: E402
        _DcControlClient,
        _stand_up_stack,
        _tear_down_stack,
    )

    stack = await _stand_up_stack(tmp_path)
    api = _ApiClient()
    dc = _DcControlClient()
    try:
        await api.connect(stack.web.port)
        await api.attach(None)
        # The control channel's 5 s attach window starts at ICE connect and
        # the session TTL runs from acquisition, so (like every attach-path
        # test) the slow ICE connect comes first and acquisition plus the
        # attach frame follow back to back.
        await dc.connect(stack.web)
        resp = await api.request(
            1,
            "POST",
            "/api/v1/controller",
            headers={"content-type": "application/json"},
            body=json.dumps({"kind": "pro"}).encode(),
        )
        assert resp.status == 201, (resp.status, resp.body[:200])
        key = json.loads(resp.body.decode())["controller_key"]
        hello = await dc.attach(key)
        assert hello["type"] == "hello"
        # And /capabilities (which needs a radio, unlike /info) is
        # byte-identical over the api channel and over HTTP.
        resp = await api.request(2, "GET", "/api/v1/capabilities")
        assert resp.status == 200, (resp.status, resp.body[:200])
        http_status, http_body = await _http_raw(
            stack.web.port, "GET", "/api/v1/capabilities"
        )
        assert http_status == 200, http_status
        assert resp.body == http_body
    finally:
        await api.close()
        await dc.close()
        await _tear_down_stack(stack)


@_webrtc
async def test_api_large_response_arrives_in_chunks() -> None:
    """A ~300 KB response arrives intact in <=16 KB RES_BODY frames."""
    from unittest.mock import patch

    from rigplane.web import server as server_module

    big = {"layers": [{"id": i, "name": "x" * 300} for i in range(1100)]}
    raw = json.dumps(big, separators=(",", ":")).encode()
    assert len(raw) > 300_000, len(raw)

    async def _big_layers(writer: Any) -> None:
        await server_module._send_response(
            writer, 200, "OK", raw, {"Content-Type": "application/json"}
        )

    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        with patch.object(
            WebServer,
            "_serve_band_plan_layers",
            lambda self, writer: _big_layers(writer),
        ):
            resp = await client.request(1, "GET", "/api/v1/band-plan/layers")
        assert resp.status == 200, (resp.status, resp.body[:200])
        assert resp.body == raw
        assert len(resp.body) > 300_000
    finally:
        await _tear_down(server, client)


@_webrtc
@pytest.mark.realtime(
    reason="a deliberately slow (3 s) request proves in real time that "
    "parallel requests do not head-of-line block behind it"
)
async def test_api_concurrent_requests_do_not_block() -> None:
    """Slow-first: 9 fast requests finish while the slow one stays blocked.

    The slow request goes out first and its handler blocks on an event;
    all 9 fast requests must complete BEFORE the event is released, so a
    sequential dispatcher (which would hold the fast ones behind the slow
    one) fails this test.
    """
    from unittest.mock import patch

    from rigplane.web import server as server_module

    server = await _stand_up_light()
    client = _ApiClient()
    entered = asyncio.Event()
    release = asyncio.Event()
    try:
        await client.connect(server.port)
        await client.attach(None)

        async def _slow_caps(self: WebServer, writer: Any, headers: Any = None) -> None:
            # Canned: /capabilities needs a radio the light stack lacks.
            entered.set()
            await release.wait()
            await server_module._send_response(
                writer,
                200,
                "OK",
                b'{"slow":true}',
                {"Content-Type": "application/json"},
            )

        async def _one(req_id: int, path: str) -> _Response:
            return await client.request(req_id, "GET", path)

        with patch.object(WebServer, "_serve_capabilities", _slow_caps):
            slow = asyncio.ensure_future(_one(1, "/api/v1/capabilities"))
            await await_until(
                entered.is_set,
                timeout=10.0,
                description="slow handler blocked on the gate",
            )
            fast = [
                asyncio.ensure_future(_one(i, "/api/v1/info")) for i in range(2, 11)
            ]
            results = await asyncio.wait_for(asyncio.gather(*fast), timeout=10.0)
            assert all(r.status == 200 for r in results)
            # The slow request is still gated: nothing answered it while
            # the fast ones completed (no head-of-line blocking).
            assert not slow.done(), "slow request answered before release"
            release.set()
            slow_resp = await asyncio.wait_for(slow, timeout=10.0)
            assert slow_resp.status == 200, slow_resp.body[:200]
    finally:
        release.set()
        await _tear_down(server, client)


# ---------------------------------------------------------------------------
# Errors: routing, framing, limits, cancellation, deadline.
# ---------------------------------------------------------------------------


@_webrtc
async def test_api_unknown_path_is_404() -> None:
    """A path outside the allow-list answers 404, like HTTP would."""
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        resp = await client.request(1, "GET", "/api/v1/nonexistent")
        assert resp.status == 404, (resp.status, resp.body[:200])
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_webrtc_signalling_routes_unreachable() -> None:
    """A session cannot open another peer connection over its api channel.

    The signalling routes are in the router table (HTTP serves them on a
    WebRTC-enabled server), but the api channel answers 404 and no second
    session is negotiated.
    """
    from rigplane.web import api_channel as api_mod
    from rigplane.web import web_routing

    signalling = [
        route
        for route in web_routing.API_ROUTE_TABLE
        if route.path.startswith(api_mod.API_CHANNEL_SIGNALLING_PREFIX)
    ]
    assert {route.path for route in signalling} == {
        "/api/v1/transport/webrtc/offer",
        "/api/v1/transport/webrtc/ice-candidate",
        "/api/v1/transport/webrtc/close",
    }
    for route in signalling:
        for method in route.methods or ("POST",):
            assert not api_mod.api_path_allowed(method, route.path), route.path

    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        sessions_before = len(server._webrtc_session_manager()._sessions)  # noqa: SLF001
        # Signalling bodies come from the producer contracts so the
        # fixtures cannot drift from the wire the HTTP routes accept.
        offer = json.dumps(WebRtcOffer(sdp="v=0\r\n").to_json()).encode()
        resp = await client.request(
            1,
            "POST",
            "/api/v1/transport/webrtc/offer",
            headers={"content-type": "application/json"},
            body=offer,
        )
        assert resp.status == 404, (resp.status, resp.body[:200])
        ice_dto = WebRtcIceCandidate(session_id="x", candidate=None)
        ice = json.dumps(ice_dto.to_json()).encode()
        resp = await client.request(
            2,
            "POST",
            "/api/v1/transport/webrtc/ice-candidate",
            headers={"content-type": "application/json"},
            body=ice,
        )
        assert resp.status == 404, (resp.status, resp.body[:200])
        close = json.dumps(WebRtcClose().to_json()).encode()
        resp = await client.request(
            3,
            "POST",
            "/api/v1/transport/webrtc/close",
            headers={"content-type": "application/json"},
            body=close,
        )
        assert resp.status == 404, (resp.status, resp.body[:200])
        assert len(server._webrtc_session_manager()._sessions) == sessions_before  # noqa: SLF001
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_tx_bodies_refused_before_dispatch() -> None:
    """TX-capable bodies are refused 403 before dispatch, on the light stack.

    POST /managed-transmit/command and POST /civ/transaction key the
    transmitter; over a data channel the UI keys PTT through the control
    channel command instead, fenced by the controller session. Reachability
    follows routing (every table entry answers), but transmit-capable
    bodies never reach the shared dispatch: they answer 403
    ``controller_tx_unsupported``. A malformed body still passes through
    to the dispatch, which answers with its own error.
    """
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        refused = (
            (1, "/api/v1/managed-transmit/command", {"operation": "transmit_on"}),
            (2, "/api/v1/civ/transaction", {"command": 3, "expect": "data"}),
        )
        for req_id, path, payload in refused:
            resp = await client.request(
                req_id,
                "POST",
                path,
                headers={"content-type": "application/json"},
                body=json.dumps(payload).encode(),
            )
            assert resp.status == 403, (path, resp.status, resp.body[:200])
            assert json.loads(resp.body.decode()) == {
                "error": "controller_tx_unsupported"
            }, resp.body[:200]
        # And the channel still serves afterwards.
        resp = await client.request(3, "GET", "/api/v1/info")
        assert resp.status == 200
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_new_table_route_reachable_without_channel_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A route added to the router table is served over api with no channel change.

    The test-only route lands as one ``API_ROUTE_TABLE`` entry (the way a
    real route lands); ``api_channel.py`` is untouched and still serves it,
    while per-body TX refusal keeps refusing on the same channel.
    """
    from rigplane.web import api_channel as api_mod
    from rigplane.web import server as server_module
    from rigplane.web import web_routing

    async def _test_only_ping(
        server: WebServer,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
        query: dict[str, list[str]] | None,
    ) -> None:
        await server_module._send_response(
            writer,
            200,
            "OK",
            b'{"pong":true}',
            {"Content-Type": "application/json"},
        )

    monkeypatch.setattr(
        web_routing,
        "API_ROUTE_TABLE",
        web_routing.API_ROUTE_TABLE
        + (web_routing.ApiRoute(("GET",), "/api/v1/_test/ping", _test_only_ping),),
    )
    assert api_mod.api_path_allowed("GET", "/api/v1/_test/ping")
    assert not api_mod.api_path_allowed("POST", "/api/v1/_test/ping")

    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        resp = await client.request(1, "GET", "/api/v1/_test/ping")
        assert resp.status == 200, (resp.status, resp.body[:200])
        assert json.loads(resp.body.decode()) == {"pong": True}
        refused = await client.request(
            2,
            "POST",
            "/api/v1/managed-transmit/command",
            headers={"content-type": "application/json"},
            body=json.dumps({"operation": "transmit_on"}).encode(),
        )
        assert refused.status == 403, (refused.status, refused.body[:200])
    finally:
        await _tear_down(server, client)


def test_api_wire_definition_is_typed_and_json_stable() -> None:
    """The wire description is a typed contract, JSON-stable, value-pinned.

    The test consumes the producer's own frozen dataclasses (not a
    re-listed dict), pins every value against this file's independent
    mirrors (not the module constants the description is built from), so
    drift in either copy fails, and proves the typed record round-trips
    through JSON unchanged.
    """
    import dataclasses

    from rigplane.web import api_channel as api_mod

    definition = api_mod.api_channel_wire_definition()
    assert isinstance(definition, api_mod.ApiWireDefinition)
    assert isinstance(definition.header, api_mod.ApiWireHeader)
    assert isinstance(definition.message_types, api_mod.ApiWireMessageTypes)
    assert isinstance(definition.limits, api_mod.ApiWireLimits)
    assert all(
        isinstance(field, api_mod.ApiWireHeaderField)
        for field in definition.header.fields
    )
    assert definition.version == _API_VERSION
    types = definition.message_types
    assert (
        types.REQ_HEAD,
        types.REQ_BODY,
        types.RES_HEAD,
        types.RES_BODY,
        types.END,
        types.ERROR,
        types.CANCEL,
    ) == (1, 2, 3, 4, 5, 6, 7)
    assert definition.header.size_bytes == _HEADER.size
    assert struct.Struct(definition.header.layout).size == _HEADER.size
    assert struct.Struct(definition.header.layout).pack(1, 2, 3, 0) == _HEADER.pack(
        1, 2, 3, 0
    )
    limits = definition.limits
    assert limits.response_chunk_bytes == _CHUNK
    assert limits.max_request_body_bytes == 1024 * 1024
    assert limits.max_in_flight_requests == 32
    assert limits.request_deadline_s == 15.0
    assert limits.send_high_water_bytes == 32 * 1024
    assert limits.send_low_water_bytes == 16 * 1024
    wire = dataclasses.asdict(definition)
    wire.pop("payloads")  # pinned in tests/test_api_channel_wire_json.py
    # The K5 channel set, pinned row by row in tests/test_webrtc_split_channel.py.
    assert len(wire.pop("data_channels")) == 6
    assert json.loads(json.dumps(wire)) == {
        "version": _API_VERSION,
        "header": {
            "layout": ">BBIB",
            "fields": [
                {"name": "version", "type": "u8"},
                {"name": "type", "type": "u8"},
                {"name": "request_id", "type": "u32be"},
                {"name": "flags", "type": "u8"},
            ],
            "size_bytes": _HEADER.size,
            "flags": "reserved, always sent as 0 and ignored on receipt",
        },
        "message_types": {
            "REQ_HEAD": 1,
            "REQ_BODY": 2,
            "RES_HEAD": 3,
            "RES_BODY": 4,
            "END": 5,
            "ERROR": 6,
            "CANCEL": 7,
        },
        "limits": {
            "response_chunk_bytes": _CHUNK,
            "max_request_body_bytes": 1024 * 1024,
            "max_in_flight_requests": 32,
            "request_deadline_s": 15.0,
            "send_high_water_bytes": 32 * 1024,
            "send_low_water_bytes": 16 * 1024,
        },
    }


@_webrtc
async def test_api_bad_version_errors_and_closes() -> None:
    """A version mismatch answers ERROR and then closes the channel."""
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        client.send_raw(_frame(_REQ_HEAD, 1, _head("GET", "/api/v1/info"), version=99))
        try:
            await client._next_for(1)
        except _ApiError as exc:
            assert exc.code == "bad_version", exc.code
        else:  # pragma: no cover
            raise AssertionError("expected ERROR bad_version")
        await await_until(
            lambda: (
                client._closed.is_set()
                or (
                    client._channel is not None
                    and client._channel.readyState == "closed"
                )
            ),
            timeout=10.0,
            description="api channel closed after bad version",
        )
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_unknown_type_preserves_in_flight_request() -> None:
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        client.send_raw(_frame(_REQ_HEAD, 1, _head("GET", "/api/v1/info")))
        client.send_raw(_frame(255, 1, b"future payload"))
        client.send_raw(_frame(_END, 1, b""))

        msg_type, payload = await client._next_for(1)
        assert msg_type == _RES_HEAD
        assert json.loads(payload)["status"] == 200
        msg_type, payload = await client._next_for(1)
        assert msg_type == _RES_BODY
        assert json.loads(payload)["connection"]
        assert await client._next_for(1) == (_END, b"")
        assert (await client.request(2, "GET", "/api/v1/info")).status == 200
        assert client._queues[1].empty()
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_malformed_frames_error_without_closing() -> None:
    """Short frames and bad JSON answer ERROR; the channel stays usable."""
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        # A runt that cannot even carry the 7-byte header (id 0: no request).
        client.send_raw(b"\x01\x02")
        await client.expect_error(0, "malformed")
        # A well-formed header with a non-JSON head payload.
        client.send_raw(_frame(_REQ_HEAD, 1, b"{nope"))
        await client.expect_error(1, "malformed")
        # A head naming a wrong-typed field.
        client.send_raw(
            _frame(_REQ_HEAD, 2, json.dumps({"method": "GET", "path": 42}).encode())
        )
        await client.expect_error(2, "malformed")
        # The channel still serves afterwards, with fresh ids.
        resp = await client.request(3, "GET", "/api/v1/info")
        assert resp.status == 200
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_deeply_nested_head_is_malformed_not_fatal() -> None:
    """A deeply nested head answers ERROR malformed, not a dead channel.

    ``json.loads`` raises ``RecursionError`` (not ``ValueError``) past the
    interpreter's recursion limit; the head parser must normalise it into the existing
    ``malformed`` ERROR instead of letting it escape and kill the receive
    loop. A valid request on the same channel still works afterwards.
    """
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        # 8000 levels: past the recursion limit, inside the 16 KB frame rule.
        nested = ("[" * 8_000 + "]" * 8_000).encode()
        client.send_raw(_frame(_REQ_HEAD, 1, nested))
        await client.expect_error(1, "malformed")
        # The receive loop survived: a fresh id is served on this channel.
        resp = await client.request(2, "GET", "/api/v1/info")
        assert resp.status == 200, resp.body[:200]
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_reused_id_is_rejected() -> None:
    """Request ids are strictly increasing: reuse answers ERROR stale."""
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        resp = await client.request(5, "GET", "/api/v1/info")
        assert resp.status == 200
        client.send_raw(_frame(_REQ_HEAD, 5, _head("GET", "/api/v1/info")))
        client.send_raw(_frame(_END, 5, b""))
        await client.expect_error(5, "stale_id")
        client.send_raw(_frame(_REQ_HEAD, 4, _head("GET", "/api/v1/info")))
        client.send_raw(_frame(_END, 4, b""))
        await client.expect_error(4, "stale_id")
        resp = await client.request(6, "GET", "/api/v1/info")
        assert resp.status == 200
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_body_over_1mb_is_rejected() -> None:
    """An assembled body past 1 MB answers ERROR too_large, no dispatch."""
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        client.send_raw(
            _frame(
                _REQ_HEAD,
                1,
                _head(
                    "POST",
                    "/api/v1/eibi/fetch",
                    headers={"content-type": "application/json"},
                ),
            )
        )
        big = b"x" * (1024 * 1024 + 1)
        for off in range(0, len(big), _CHUNK):
            client.send_raw(_frame(_REQ_BODY, 1, big[off : off + _CHUNK]))
        await client.expect_error(1, "too_large")
        # The next id is still accepted: the rejected request holds no slot.
        resp = await client.request(2, "GET", "/api/v1/info")
        assert resp.status == 200
    finally:
        await _tear_down(server, client)


async def test_api_body_chunks_retained_by_bytes() -> None:
    """Many empty + 1-byte chunks: one bytearray bounded by bytes.

    50k empty frames retain nothing; 1-byte chunks accumulate exactly to
    the 1 MB cap and the next byte refuses ``too_large`` with the slot
    released. A flood of empties alone never trips the cap and the request
    still completes.
    """
    from rigplane.web import api_channel as api_mod

    def _head_payload() -> bytes:
        return json.dumps(
            {"method": "GET", "path": "/api/v1/info", "query": {}, "headers": {}}
        ).encode()

    def _terminal_errors() -> list[tuple[int, dict[str, str]]]:
        found: list[tuple[int, dict[str, str]]] = []
        for frame in conn.sent:
            assert len(frame) >= 7
            _version, msg_type, req_id, _flags = struct.unpack(">BBIB", frame[:7])
            if msg_type == _ERROR:
                found.append((req_id, json.loads(frame[7:].decode())))
        return found

    conn = _StubConn()
    server = WebServer(None, WebConfig())
    handler = api_mod.ApiChannelHandler(conn, server, ("stub", 0))
    await handler._on_head(1, _head_payload())
    state = handler._requests[1]
    for _ in range(50_000):
        handler._on_body(1, b"")
    assert isinstance(state.buf, bytearray)
    assert len(state.buf) == 0
    for _ in range(api_mod.MAX_REQUEST_BODY_BYTES):
        handler._on_body(1, b"x")
    assert len(state.buf) == api_mod.MAX_REQUEST_BODY_BYTES
    handler._on_body(1, b"y")
    assert 1 not in handler._requests
    assert handler._in_flight == 0
    await await_until(
        lambda: any(req_id == 1 for req_id, _err in _terminal_errors()),
        timeout=10.0,
        description="too_large ERROR sent",
    )
    assert (1, {"code": "too_large", "message": "request body too large"}) in [
        (req_id, {"code": err["code"], "message": err["message"]})
        for req_id, err in _terminal_errors()
    ]

    # Empties alone: no cap trip, the request still completes 200.
    await handler._on_head(2, _head_payload())
    for _ in range(10_000):
        handler._on_body(2, b"")
    handler._on_end(2)
    task = handler._requests[2].task
    assert task is not None
    await asyncio.wait_for(task, timeout=10.0)
    assert handler._in_flight == 0
    statuses = {}
    for frame in conn.sent:
        _version, msg_type, req_id, _flags = struct.unpack(">BBIB", frame[:7])
        if msg_type == _RES_HEAD:
            statuses[req_id] = json.loads(frame[7:].decode())["status"]
    assert statuses.get(2) == 200, statuses
    await handler.run()
    assert handler.done


@_webrtc
async def test_api_33rd_in_flight_is_busy() -> None:
    """32 requests in flight is the cap: the 33rd HEAD answers ERROR busy."""
    from unittest.mock import patch

    from rigplane.web import server as server_module

    server = await _stand_up_light()
    client = _ApiClient()
    gate = asyncio.Event()
    started = 0

    async def _gated_caps(self: WebServer, writer: Any, headers: Any = None) -> None:
        nonlocal started
        started += 1
        await gate.wait()
        # Canned: /capabilities needs a radio the light stack lacks.
        await server_module._send_response(
            writer, 200, "OK", b'{"gated":true}', {"Content-Type": "application/json"}
        )

    try:
        await client.connect(server.port)
        await client.attach(None)
        with patch.object(WebServer, "_serve_capabilities", _gated_caps):
            for req_id in range(1, 33):
                client.send_raw(
                    _frame(_REQ_HEAD, req_id, _head("GET", "/api/v1/capabilities"))
                )
                client.send_raw(_frame(_END, req_id, b""))
            # Every dispatched request parks on the gate holding its slot;
            # only then is the 33rd HEAD guaranteed to see a full house.
            await await_until(
                lambda: started == 32,
                timeout=10.0,
                description="32 api requests in flight",
            )
            client.send_raw(_frame(_REQ_HEAD, 33, _head("GET", "/api/v1/capabilities")))
            client.send_raw(_frame(_END, 33, b""))
            await client.expect_error(33, "busy")
            gate.set()
            for req_id in range(1, 33):
                msg_type, payload = await client._next_for(req_id)
                assert msg_type == _RES_HEAD, (req_id, msg_type)
                obj = json.loads(payload.decode())
                assert obj["status"] == 200, (req_id, obj)
    finally:
        gate.set()
        await _tear_down(server, client)


@_webrtc
async def test_api_cancel_drops_request() -> None:
    """CANCEL before END: no response frames, the slot and id are handled."""
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        client.send_raw(_frame(_REQ_HEAD, 1, _head("GET", "/api/v1/info")))
        client.send_raw(_frame(_CANCEL, 1, b""))
        client.send_raw(_frame(_END, 1, b""))
        # No RES_HEAD/RES_BODY/END must arrive for the cancelled request.
        with pytest.raises(asyncio.TimeoutError):
            await client._next_for(1, timeout=1.0)
        # A fresh id still works.
        resp = await client.request(2, "GET", "/api/v1/info")
        assert resp.status == 200
    finally:
        await _tear_down(server, client)


@_webrtc
@pytest.mark.realtime(
    reason="controller sessions carry a 6 s TTL while webrtc ICE setup "
    "takes seconds, so the test pins session deadlines to the real clock"
)
async def test_api_requests_do_not_inherit_attachment_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Api requests carry their own credential, like HTTP: no ambient ticket.

    A keyed api attach must not leak its ticket into request tasks. A
    probe route reports the ticket the request runs as: without a header
    the api lane must act sessionless (HTTP parity), with another
    session's header it must act as that session (HTTP parity), and both
    parities hold after the named session ends.
    """
    import time as _time

    from rigplane.web import server as server_module
    from rigplane.web.web_routing import ApiRoute
    from rigplane.web import web_routing
    from rigplane.runtime.controller_authority import ControllerError

    async def _probe_ambient(
        server: WebServer,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
        query: dict[str, list[str]] | None,
    ) -> None:
        try:
            ticket = server._controller.capture()  # noqa: SLF001
            body = json.dumps({"tx_owner": ticket.tx_owner}).encode()
        except ControllerError as exc:
            body = json.dumps({"refused": exc.code}).encode()
        await server_module._send_response(
            writer, 200, "OK", body, {"Content-Type": "application/json"}
        )

    monkeypatch.setattr(
        web_routing,
        "API_ROUTE_TABLE",
        web_routing.API_ROUTE_TABLE
        + (ApiRoute(("GET",), "/api/v1/_test/ambient", _probe_ambient),),
    )

    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)

        async def _api_grant(req_id: int) -> str:
            grant = await client.request(
                req_id,
                "POST",
                "/api/v1/controller",
                headers={"content-type": "application/json"},
                body=json.dumps({"kind": "pro"}).encode(),
            )
            assert grant.status == 201, (grant.status, grant.body[:200])
            return str(json.loads(grant.body.decode())["controller_key"])

        key_a = await _api_grant(1)
        key_b = await _api_grant(2)
        controller = server._controller  # noqa: SLF001
        for session in controller._sessions.values():  # noqa: SLF001
            session.deadline = _time.monotonic() + 120.0

        keyed = _ApiClient()
        await keyed.connect(server.port)
        await keyed.attach(key_a)
        try:

            async def _keyed_probe(
                req_id: int, key: str | None
            ) -> tuple[int, dict[str, Any]]:
                headers: dict[str, str] = {}
                if key is not None:
                    headers["x-rigplane-controller"] = key
                resp = await keyed.request(
                    req_id, "GET", "/api/v1/_test/ambient", headers=headers
                )
                return resp.status, json.loads(resp.body.decode())

            async def _http_probe(key: str | None) -> tuple[int, dict[str, Any]]:
                headers: dict[str, str] = {}
                if key is not None:
                    headers["X-RigPlane-Controller"] = key
                status, body = await _http_request(
                    server.port, "GET", "/api/v1/_test/ambient", headers=headers
                )
                return status, json.loads(body.decode())

            # Alive: omitted header acts sessionless, other key acts as it.
            status, api_owner = await _keyed_probe(1, None)
            http_status, http_owner = await _http_probe(None)
            assert (
                (status, api_owner)
                == (http_status, http_owner)
                == (
                    200,
                    {"tx_owner": None},
                )
            )
            status, api_owner = await _keyed_probe(2, key_b)
            http_status, http_owner = await _http_probe(key_b)
            assert status == http_status == 200
            assert api_owner == http_owner
            assert api_owner["tx_owner"] is not None

            # After the other session expires, its header refuses on both
            # lanes with the same code; the omitted header stays sessionless.
            controller = server._controller  # noqa: SLF001
            for session in controller._sessions.values():  # noqa: SLF001
                if session.key == key_b:
                    session.deadline = 0.0
            with pytest.raises(ControllerError):
                controller.credential(key_b)
            status, api_refused = await _keyed_probe(3, key_b)
            http_status, http_refused = await _http_probe(key_b)
            assert (status, api_refused) == (http_status, http_refused)
            assert status == 403, (status, api_refused)
            status, api_owner = await _keyed_probe(4, None)
            http_status, http_owner = await _http_probe(None)
            assert (
                (status, api_owner)
                == (http_status, http_owner)
                == (
                    200,
                    {"tx_owner": None},
                )
            )
        finally:
            with contextlib.suppress(Exception):
                await keyed.close()
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down(server)


@_webrtc
async def test_api_keyless_survives_revoke_like_http() -> None:
    """A keyless api request still answers like HTTP after a revoke.

    The offer HTTP request binds its ticket while the peer connection is
    negotiated; the session tasks must not start with it. Otherwise
    ``revoke()`` (a radio reconnect) fails every later keyless api
    request with 403 ``controller_invalid`` while plain HTTP answers 200.
    """
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        resp = await client.request(1, "GET", "/api/v1/info")
        assert resp.status == 200, (resp.status, resp.body[:200])
        server._controller.revoke()  # noqa: SLF001 — a reconnect bumps this
        resp = await client.request(2, "GET", "/api/v1/info")
        http_status, http_body = await _http_request(server.port, "GET", "/api/v1/info")
        assert http_status == 200, http_status
        assert resp.status == 200, (resp.status, resp.body[:200])
        api_obj = json.loads(resp.body.decode())
        http_obj = json.loads(http_body.decode())
        # `connection.wsClients` counts live TCP-connection tasks: masked
        # like in test_api_info_matches_http_parsed_json, not a fidelity gap.
        for obj in (api_obj, http_obj):
            obj["connection"]["wsClients"] = -1
        assert api_obj == http_obj
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_revoked_key_stays_refused_after_revoke() -> None:
    """A keyed api request with a revoked key is still refused 403.

    A real revoke keeps fencing the old session: the revoked key refuses
    with ``controller_invalid`` over the api channel and over plain HTTP
    alike, while a keyless request on the same channel keeps answering.
    """
    server = await _stand_up_light()
    client = _ApiClient()
    try:
        await client.connect(server.port)
        await client.attach(None)
        grant = await client.request(
            1,
            "POST",
            "/api/v1/controller",
            headers={"content-type": "application/json"},
            body=json.dumps({"kind": "pro"}).encode(),
        )
        assert grant.status == 201, (grant.status, grant.body[:200])
        key = str(json.loads(grant.body.decode())["controller_key"])
        server._controller.revoke()  # noqa: SLF001 — a reconnect bumps this
        keyed = await client.request(
            2,
            "GET",
            "/api/v1/info",
            headers={"x-rigplane-controller": key},
        )
        assert keyed.status == 403, (keyed.status, keyed.body[:200])
        assert json.loads(keyed.body.decode()) == {"error": "controller_invalid"}
        http_status, http_body = await _http_request(
            server.port,
            "GET",
            "/api/v1/info",
            headers={"X-RigPlane-Controller": key},
        )
        assert http_status == 403, (http_status, http_body[:200])
        assert json.loads(http_body.decode()) == {"error": "controller_invalid"}
        fresh = await client.request(3, "GET", "/api/v1/info")
        assert fresh.status == 200, (fresh.status, fresh.body[:200])
    finally:
        await _tear_down(server, client)


@_webrtc
@pytest.mark.realtime(reason="real UDP simulator, real radio reconnect timing")
async def test_api_keyless_survives_radio_reconnect() -> None:
    """A keyless api request answers 200 on the same session after a drop.

    The offer HTTP request binds its ticket while the peer connection is
    negotiated; no session task may start with it. A real LAN drop revokes
    the controller (generation bump) and the radio reconnects within about
    a second; without the detach every later keyless api request fails 403
    ``controller_invalid`` on a healthy, reconnected radio.
    """
    from _perf_helpers import fast_connect
    from rigplane.radio import IcomRadio
    from testkit.ic7610_fakes import ic7610_lan_fake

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
    web: WebServer | None = None
    client = _ApiClient()
    try:
        with fast_connect():
            await radio.connect()
        web = WebServer(
            radio,
            WebConfig(host="127.0.0.1", port=0, discovery=False, webrtc_enabled=True),
        )
        await web.start()
        await client.connect(web.port)
        await client.attach(None)
        first = await client.request(1, "GET", "/api/v1/info")
        assert first.status == 200, (first.status, first.body[:200])
        controller = web._controller  # noqa: SLF001
        generation = controller.generation
        sim.drop_session(at=0.1, notice=True)
        await await_until(
            lambda: controller.generation > generation and radio.connected,
            timeout=45.0,
            description="controller revoked and radio reconnected after the drop",
        )
        second = await client.request(2, "GET", "/api/v1/info")
        assert second.status == 200, (second.status, second.body[:200])
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        if web is not None:
            with contextlib.suppress(Exception):
                await web._webrtc_sessions.close_all()  # noqa: SLF001
            with contextlib.suppress(Exception):
                await web.stop()
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()


@_webrtc
@pytest.mark.realtime(
    reason="waits for real channel close/timeout signals (webrtc ICE plus "
    "2 s no-response timeouts) that the virtual clock cannot produce"
)
async def test_api_two_channels_share_one_key() -> None:
    """Two api channels on one key: independent lifecycle, full cleanup.

    Both attach with the same controller key and serve; closing either
    first leaves the other serving on its own lifecycle entry; session
    expiry and key release then close every remaining channel and empty
    the session, after which the key is refused.
    """
    import time as _time

    from rigplane.runtime.controller_authority import ControllerError

    server = await _stand_up_light()
    clients: list[_ApiClient] = []
    try:
        prober = _ApiClient()
        clients.append(prober)
        await prober.connect(server.port)
        await prober.attach(None)

        async def _grant() -> str:
            grant = await prober.request(
                len(prober._queues) + 1,
                "POST",
                "/api/v1/controller",
                headers={"content-type": "application/json"},
                body=json.dumps({"kind": "pro"}).encode(),
            )
            assert grant.status == 201, (grant.status, grant.body[:200])
            return str(json.loads(grant.body.decode())["controller_key"])

        async def _keyed(key: str) -> _ApiClient:
            client = _ApiClient()
            clients.append(client)
            await client.connect(server.port)
            await client.attach(key)
            return client

        def _bump_deadlines(seconds: float) -> None:
            controller = server._controller  # noqa: SLF001
            for session in controller._sessions.values():  # noqa: SLF001
                session.deadline = _time.monotonic() + seconds

        def _channel_count() -> int:
            controller = server._controller  # noqa: SLF001
            return sum(
                len(session.channels)  # noqa: SLF001
                for session in controller._sessions.values()  # noqa: SLF001
            )

        async def _expect_no_response(client: _ApiClient, req_id: int) -> None:
            """The channel is dead server-side: send fails or no frame comes.

            The server abort closes its side of the data channel; whether
            the SCTP close has reached this peer already decides between
            an ``InvalidStateError`` send failure and a response timeout —
            both prove the request can never be answered.
            """
            from aiortc.exceptions import InvalidStateError  # noqa: E402

            try:
                client.send_raw(_frame(_REQ_HEAD, req_id, _head("GET", "/api/v1/info")))
                client.send_raw(_frame(_END, req_id, b""))
            except InvalidStateError:
                return
            with pytest.raises(asyncio.TimeoutError):
                await client._next_for(req_id, timeout=2.0)

        key = await _grant()
        _bump_deadlines(120.0)
        first = await _keyed(key)
        second = await _keyed(key)
        controller = server._controller  # noqa: SLF001
        await await_until(
            lambda: _channel_count() == 2,
            timeout=10.0,
            description="two api channels attached",
        )
        for client in (first, second):
            resp = await client.request(1, "GET", "/api/v1/info")
            assert resp.status == 200, (resp.status, resp.body[:200])

        # Closing the first leaves the second serving on its own entry.
        await first.close()
        await await_until(
            lambda: _channel_count() == 1,
            timeout=10.0,
            description="first api channel detached",
        )
        resp = await second.request(2, "GET", "/api/v1/info")
        assert resp.status == 200, (resp.status, resp.body[:200])

        # Session expiry closes the remaining channel and empties cleanup.
        for session in controller._sessions.values():  # noqa: SLF001
            session.deadline = 0.0
        with pytest.raises(ControllerError):
            controller.credential(key)
        await await_until(
            lambda: not controller._sessions,  # noqa: SLF001
            timeout=10.0,
            description="expired session cleaned up",
        )
        await _expect_no_response(second, 3)

        # A fresh session: closing the second-attached channel first, then
        # release, closes everything and invalidates the key.
        key2 = await _grant()
        _bump_deadlines(120.0)
        third = await _keyed(key2)
        fourth = await _keyed(key2)
        await await_until(
            lambda: _channel_count() == 2,
            timeout=10.0,
            description="two api channels attached again",
        )
        for client in (third, fourth):
            resp = await client.request(1, "GET", "/api/v1/info")
            assert resp.status == 200, (resp.status, resp.body[:200])
        await fourth.close()
        await await_until(
            lambda: _channel_count() == 1,
            timeout=10.0,
            description="second-attached api channel detached",
        )
        resp = await third.request(2, "GET", "/api/v1/info")
        assert resp.status == 200, (resp.status, resp.body[:200])
        await controller.release(key2)
        await await_until(
            lambda: not controller._sessions,  # noqa: SLF001
            timeout=10.0,
            description="released session cleaned up",
        )
        await _expect_no_response(third, 3)
        with pytest.raises(ControllerError):
            controller.credential(key2)
        # The dead key is refused at attach too.
        fifth = _ApiClient()
        clients.append(fifth)
        await fifth.connect(server.port)
        assert fifth._channel is not None
        fifth._channel.send(
            json.dumps(
                {
                    "type": "attach",
                    "controller_key": key2,
                    "state_delta": 2,
                    "role": "primary",
                }
            )
        )
        await await_until(
            lambda: fifth._closed.is_set(),
            timeout=10.0,
            description="attach with dead key refused",
        )
    finally:
        for client in clients:
            with contextlib.suppress(Exception):
                await client.close()
        await _tear_down(server)


@_webrtc
async def test_api_cancel_after_end_drops_dispatched_request() -> None:
    """CANCEL after END cancels the dispatched task and releases its slot.

    The slow request is parked inside its handler when CANCEL arrives;
    after the release it must answer nothing, while fast requests served
    meanwhile and afterwards prove the slot was released.
    """
    from unittest.mock import patch

    from rigplane.web import server as server_module

    server = await _stand_up_light()
    client = _ApiClient()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _gated_caps(self: WebServer, writer: Any, headers: Any = None) -> None:
        entered.set()
        await release.wait()
        # Canned: /capabilities needs a radio the light stack lacks.
        await server_module._send_response(
            writer, 200, "OK", b'{"gated":true}', {"Content-Type": "application/json"}
        )

    try:
        await client.connect(server.port)
        await client.attach(None)
        with patch.object(WebServer, "_serve_capabilities", _gated_caps):
            client.send_raw(_frame(_REQ_HEAD, 1, _head("GET", "/api/v1/capabilities")))
            client.send_raw(_frame(_END, 1, b""))
            await await_until(
                lambda: entered.is_set(),
                timeout=10.0,
                description="slow api request inside handler",
            )
            client.send_raw(_frame(_CANCEL, 1, b""))
            # A fast request completes while the slow one is parked.
            resp = await client.request(2, "GET", "/api/v1/info")
            assert resp.status == 200, (resp.status, resp.body[:200])
            release.set()
            # The cancelled request answers nothing.
            with pytest.raises(asyncio.TimeoutError):
                await client._next_for(1, timeout=1.0)
            # Its slot is released: a fresh request works.
            resp = await client.request(3, "GET", "/api/v1/info")
            assert resp.status == 200, (resp.status, resp.body[:200])
    finally:
        release.set()
        await _tear_down(server, client)


@_webrtc
@pytest.mark.realtime(
    reason="the slow handler outlasts the (test-shortened) request deadline "
    "in real time, proving the server answers ERROR timeout"
)
async def test_api_deadline_errors_slow_request() -> None:
    """Past the per-request deadline the server answers ERROR timeout."""
    from unittest.mock import patch

    from rigplane.web import api_channel as api_mod

    server = await _stand_up_light()
    real_caps = WebServer._serve_capabilities

    async def _slow_caps(self: WebServer, writer: Any, headers: Any = None) -> None:
        await asyncio.sleep(30.0)
        await real_caps(self, writer, headers)

    with patch.object(api_mod, "REQUEST_DEADLINE_S", 0.3):
        client = _ApiClient()
        try:
            await client.connect(server.port)
            await client.attach(None)
            with patch.object(WebServer, "_serve_capabilities", _slow_caps):
                client.send_raw(
                    _frame(_REQ_HEAD, 1, _head("GET", "/api/v1/capabilities"))
                )
                client.send_raw(_frame(_END, 1, b""))
                await client.expect_error(1, "timeout", timeout=10.0)
            # The channel stays usable after a timeout.
            resp = await client.request(2, "GET", "/api/v1/info")
            assert resp.status == 200
        finally:
            await _tear_down(server, client)


@_webrtc
@pytest.mark.realtime(
    reason="channel loss must cancel a bundle build that stays blocked "
    "in real time until the test releases it"
)
async def test_api_preview_channel_loss_cleans_abandoned_bundle() -> None:
    """Losing the channel during a preview build orphans no staging dir.

    ``build_bundle`` runs in a worker thread, so cancelling the api
    request task does not stop it: the handler must keep ownership until
    the worker finishes, then remove the abandoned staging directory.
    """
    import threading
    import zipfile
    from unittest.mock import patch

    from rigplane.web import api_channel as api_mod
    from rigplane.web.handlers import diagnostics as diag_mod

    entered = threading.Event()
    release = threading.Event()
    seen: list[Path] = []

    def _blocked_build(ctx: Any, bundle_path: Any) -> None:
        seen.append(Path(bundle_path).parent)
        entered.set()
        assert release.wait(timeout=30.0), "bundle gate never released"
        with zipfile.ZipFile(bundle_path, "w") as zf:
            zf.writestr("manifest.json", "{}")

    server = await _stand_up_light()
    client = _ApiClient()
    request_tasks: list[asyncio.Task[None]] = []
    orig_serve = api_mod.ApiChannelHandler._serve_request

    async def _spy(self: Any, req_id: int, state: Any) -> None:
        task = asyncio.current_task()
        assert task is not None
        request_tasks.append(task)
        await orig_serve(self, req_id, state)

    try:
        await client.connect(server.port)
        await client.attach(None)
        with (
            patch.object(diag_mod, "build_bundle", _blocked_build),
            patch.object(api_mod.ApiChannelHandler, "_serve_request", _spy),
        ):
            client.send_raw(
                _frame(
                    _REQ_HEAD,
                    1,
                    _head(
                        "POST",
                        "/api/v1/diagnose/preview",
                        headers={"content-type": "application/json"},
                    ),
                )
            )
            client.send_raw(_frame(_REQ_BODY, 1, b"{}"))
            client.send_raw(_frame(_END, 1, b""))
            await await_until(
                entered.is_set,
                timeout=10.0,
                description="bundle build started",
            )
            assert request_tasks, "preview request task never started"
            # Lose the channel: teardown cancels the dispatched request.
            await client.close()
            await await_until(
                lambda: request_tasks[0].cancelling() > 0 or request_tasks[0].done(),
                timeout=10.0,
                description="abandoned preview request cancelled",
            )
            # Let the worker thread finish; the handler must own it to the
            # end and remove the abandoned staging directory.
            release.set()
            await await_until(
                request_tasks[0].done,
                timeout=10.0,
                description="abandoned preview request finished",
            )
            await await_until(
                lambda: seen and not seen[0].exists(),
                timeout=10.0,
                description="abandoned staging directory removed",
            )
            assert server._diagnostics._sessions == {}  # noqa: SLF001
    finally:
        release.set()
        await _tear_down(server, client)


@_webrtc
@pytest.mark.realtime(
    reason="the request deadline must fire while a bundle build stays "
    "blocked in real time until the test releases it"
)
async def test_api_preview_deadline_cleans_abandoned_bundle() -> None:
    """A deadline during a preview build orphans no staging directory.

    Same abandoned-worker ownership as channel loss, but the cancel comes
    from the per-request deadline: the ERROR timeout is observed first
    (so cancellation is certain), then the worker is released and the
    staging directory must vanish.
    """
    import threading
    import zipfile
    from unittest.mock import patch

    from rigplane.web import api_channel as api_mod
    from rigplane.web.handlers import diagnostics as diag_mod

    entered = threading.Event()
    release = threading.Event()
    seen: list[Path] = []

    def _blocked_build(ctx: Any, bundle_path: Any) -> None:
        seen.append(Path(bundle_path).parent)
        entered.set()
        assert release.wait(timeout=30.0), "bundle gate never released"
        with zipfile.ZipFile(bundle_path, "w") as zf:
            zf.writestr("manifest.json", "{}")

    server = await _stand_up_light()
    client = _ApiClient()
    request_tasks: list[asyncio.Task[None]] = []
    orig_serve = api_mod.ApiChannelHandler._serve_request

    async def _spy(self: Any, req_id: int, state: Any) -> None:
        task = asyncio.current_task()
        assert task is not None
        request_tasks.append(task)
        await orig_serve(self, req_id, state)

    try:
        await client.connect(server.port)
        await client.attach(None)
        with (
            patch.object(api_mod, "REQUEST_DEADLINE_S", 0.5),
            patch.object(diag_mod, "build_bundle", _blocked_build),
            patch.object(api_mod.ApiChannelHandler, "_serve_request", _spy),
        ):
            client.send_raw(
                _frame(
                    _REQ_HEAD,
                    1,
                    _head(
                        "POST",
                        "/api/v1/diagnose/preview",
                        headers={"content-type": "application/json"},
                    ),
                )
            )
            client.send_raw(_frame(_REQ_BODY, 1, b"{}"))
            client.send_raw(_frame(_END, 1, b""))
            await await_until(
                entered.is_set,
                timeout=10.0,
                description="bundle build started",
            )
            assert request_tasks, "preview request task never started"
            # The deadline fires while the worker is blocked: the request is
            # cancelled, but the handler keeps ownership until the worker
            # finishes, so the timeout ERROR only goes out after release.
            await await_until(
                lambda: request_tasks[0].cancelling() > 0 or request_tasks[0].done(),
                timeout=10.0,
                description="preview request cancelled by the deadline",
            )
            release.set()
            await client.expect_error(1, "timeout", timeout=10.0)
            await await_until(
                lambda: seen and not seen[0].exists(),
                timeout=10.0,
                description="abandoned staging directory removed",
            )
            assert server._diagnostics._sessions == {}  # noqa: SLF001
            # The channel stays usable after the abandoned build.
            resp = await client.request(2, "GET", "/api/v1/info")
            assert resp.status == 200
    finally:
        release.set()
        await _tear_down(server, client)


class _StubConn:
    """In-memory connection with a controllable send buffer (no aiortc)."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.buffered = 0
        self.watermark: int | None = None

    async def recv(self) -> tuple[int, bytes]:
        raise EOFError

    async def send_text(self, text: str) -> None:
        raise AssertionError("api channel never sends text")

    async def send_binary(self, data: bytes) -> None:
        self.sent.append(bytes(data))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass

    def abort(self) -> None:
        pass

    def is_alive(self) -> bool:
        return True

    def buffered_bytes(self) -> int:
        return self.buffered

    def accepted_bytes(self) -> int:
        raise NotImplementedError

    def set_buffer_low_watermark(self, value: int) -> None:
        self.watermark = value


class _StalledConn(_StubConn):
    """A connection whose transport buffer never drains (stuck peer).

    ``recv`` blocks until ``close`` (like a real channel idling), then
    raises ``EOFError`` so the handler's receive loop ends.
    """

    def __init__(self) -> None:
        super().__init__()
        self.buffered = 300 * 1024
        self._released = asyncio.Event()
        self.close_calls = 0

    async def recv(self) -> tuple[int, bytes]:
        await self._released.wait()
        raise EOFError("stalled channel closed")

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls += 1
        self._released.set()


@pytest.mark.realtime(
    reason="the request deadline and the terminal-send bound expire in "
    "real time against a buffer that never drains"
)
async def test_api_stalled_buffer_timeout_closes_channel() -> None:
    """A stalled buffer cannot wedge a request past its deadline.

    The terminal ERROR send is bounded by the existing deadline; past it
    the unwritable channel is closed, which ends the receive loop. No
    request or background task is left behind.
    """
    from unittest.mock import patch

    from rigplane.web import api_channel as api_mod

    conn = _StalledConn()
    server = WebServer(None, WebConfig())
    handler = api_mod.ApiChannelHandler(conn, server, ("stub", 0))
    before = set(asyncio.all_tasks())
    with patch.object(api_mod, "REQUEST_DEADLINE_S", 0.2):
        run_task = asyncio.ensure_future(handler.run())
        await handler._on_head(1, _head("GET", "/api/v1/info"))
        handler._on_end(1)
        await asyncio.wait_for(run_task, timeout=10.0)
    assert handler.done
    assert conn.close_calls >= 1
    assert handler._in_flight == 0
    assert not handler._background
    leftover = (
        {task for task in asyncio.all_tasks() if not task.done()}
        - before
        - {asyncio.current_task()}
    )
    assert leftover == set()


@pytest.mark.realtime(
    reason="each oversize ERROR send waits out its bound in real time "
    "against a buffer that never drains"
)
async def test_api_repeated_oversize_leaks_no_tasks() -> None:
    """Repeated oversize bodies on a stalled channel leak no tasks.

    Every overflow send is tracked and bounded: the channel closes, the
    receive loop ends, and teardown gathers every request and background
    task.
    """
    from unittest.mock import patch

    from rigplane.web import api_channel as api_mod

    conn = _StalledConn()
    server = WebServer(None, WebConfig())
    handler = api_mod.ApiChannelHandler(conn, server, ("stub", 0))
    with patch.object(api_mod, "REQUEST_DEADLINE_S", 0.2):
        run_task = asyncio.ensure_future(handler.run())
        for req_id in range(1, 6):
            await handler._on_head(req_id, _head("GET", "/api/v1/info"))
            handler._on_body(req_id, b"x" * (api_mod.MAX_REQUEST_BODY_BYTES + 1))
        await asyncio.wait_for(run_task, timeout=10.0)
    assert handler.done
    assert conn.close_calls >= 1
    assert handler._in_flight == 0
    assert not handler._background


@pytest.mark.realtime(
    reason="proves a stalled transport buffer actually stalls the send in "
    "real time before the drain resumes it"
)
async def test_api_send_waits_while_buffer_full() -> None:
    """Sends stall past 32 KB buffered and resume intact on drain."""
    from rigplane.web import api_channel as api_mod

    conn = _StubConn()
    conn.buffered = 300 * 1024
    server = WebServer(None, WebConfig())
    handler = api_mod.ApiChannelHandler(conn, server, ("stub", 0))
    assert conn.watermark == 16 * 1024
    task: asyncio.Task[None] = asyncio.ensure_future(
        handler._send_response(
            7, 200, {"Content-Type": "application/json"}, b'{"ok":true}'
        )
    )
    await asyncio.sleep(0.2)
    assert conn.sent == [], "send must wait while the buffer is full"
    conn.buffered = 0
    await asyncio.wait_for(task, timeout=5.0)
    assert len(conn.sent) == 3  # RES_HEAD + RES_BODY + END
    assert conn.sent[-1][1] == 5  # END type byte
    assert all(frame[0] == 1 for frame in conn.sent)  # wire version


# ---------------------------------------------------------------------------
# TX admission over the api channel.
# ---------------------------------------------------------------------------


def _tx_refusal_body(resp: _Response) -> Any:
    assert resp.status == 403, (resp.status, resp.body[:200])
    obj = json.loads(resp.body.decode())
    assert obj["error"] == "controller_tx_unsupported", obj
    return obj


async def _http_request(
    port: int,
    method: str,
    path: str,
    payload: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    """Minimal raw HTTP helper with caller-supplied headers."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        head_lines = [
            f"{method} {path} HTTP/1.1",
            f"Host: 127.0.0.1:{port}",
            f"Content-Length: {len(payload)}",
            "Connection: close",
        ]
        for name, value in (headers or {}).items():
            head_lines.append(f"{name}: {value}")
        writer.write(("\r\n".join(head_lines) + "\r\n\r\n").encode() + payload)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        status = int(head.split(b" ", 2)[1])
        body = await asyncio.wait_for(reader.read(), timeout=10.0)
        return status, body
    finally:
        writer.close()


async def _http_post_keyed(
    port: int, path: str, payload: dict[str, Any], key: str
) -> tuple[int, str]:
    """Minimal keyed HTTP POST: status plus decoded body text."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        raw = json.dumps(payload).encode()
        writer.write(
            f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Content-Length: {len(raw)}\r\nContent-Type: application/json\r\n"
            f"X-RigPlane-Controller: {key}\r\n"
            "Connection: close\r\n\r\n".encode()
            + raw
        )
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        status = int(head.split(b" ", 2)[1])
        body = await asyncio.wait_for(reader.read(), timeout=10.0)
        return status, body.decode()
    finally:
        writer.close()


@_webrtc
async def test_api_tx_start_single_command_refused(tmp_path: Path) -> None:
    """Tuner start over api: 403 controller_tx_unsupported, radio not keyed."""
    from test_webrtc_attach_path import (  # noqa: E402
        _stand_up_stack,
        _tear_down_stack,
    )

    stack = await _stand_up_stack(tmp_path)
    client = _ApiClient()
    try:
        await client.connect(stack.web.port)
        await client.attach(None)
        resp = await client.request(
            1,
            "POST",
            "/api/v1/commands",
            headers={"content-type": "application/json"},
            body=json.dumps(
                {"name": "set_tuner_status", "params": {"value": 2}}
            ).encode(),
        )
        _tx_refusal_body(resp)
        assert stack.sim.ptt_on is False
        # And the channel still serves afterwards.
        resp = await client.request(2, "GET", "/api/v1/info")
        assert resp.status == 200, (resp.status, resp.body[:200])
    finally:
        await client.close()
        await _tear_down_stack(stack)


@_webrtc
async def test_api_no_registry_command_keys_the_transmitter(tmp_path: Path) -> None:
    """Every keying name the command registry accepts is refused over api.

    Sweeps ``ControlHandler._COMMANDS``: names the shared ``starts_transmission``
    classifier marks (with their keying params) answer 403; the managed PTT
    names (``ptt`` state true, ``ptt_on``) answer the HTTP dispatch's 409
    (managed momentary PTT is websocket-only), single and batch; names that do
    not exist (``set_ptt``/``set_tx``/``set_mox``/``tune``) are not keying
    commands at all. After every request the simulated radio is still unkeyed.
    The control channel keeps keying (``test_data_channel_with_key_keys_tx_like_ws``).
    """
    from rigplane.web.handlers.control import ControlHandler, starts_transmission
    from test_webrtc_attach_path import (  # noqa: E402
        _stand_up_stack,
        _tear_down_stack,
    )

    keying_params: dict[str, dict[str, object]] = {
        "send_cw_text": {"text": "TEST"},
        "set_vox": {"on": True},
        "set_tuner_status": {"value": 2},
        "set_break_in": {"mode": 1},
        "send_civ": {"data": "1c0001"},
    }
    classified = sorted(
        name
        for name in ControlHandler._COMMANDS  # noqa: SLF001
        if starts_transmission(name, keying_params.get(name, {}))
    )
    # The classifier marks exactly the keying names this sweep exercises.
    assert set(classified) == set(keying_params), classified
    managed_ptt = [("ptt", {"state": True}), ("ptt_on", {})]
    assert {name for name, _ in managed_ptt} <= set(ControlHandler._COMMANDS)  # noqa: SLF001
    for absent in ("set_ptt", "set_tx", "set_mox", "tune"):
        assert absent not in ControlHandler._COMMANDS  # noqa: SLF001

    stack = await _stand_up_stack(tmp_path)
    client = _ApiClient()
    request_id = 0
    try:
        await client.connect(stack.web.port)
        await client.attach(None)

        async def _post(path: str, body: object) -> Any:
            nonlocal request_id
            request_id += 1
            return await client.request(
                request_id,
                "POST",
                path,
                headers={"content-type": "application/json"},
                body=json.dumps(body).encode(),
            )

        for name in classified:
            step = {"name": name, "params": keying_params[name]}
            resp = await _post("/api/v1/commands", step)
            assert resp.status == 403, (name, resp.status, resp.body[:200])
            resp = await _post("/api/v1/commands/batch", {"steps": [step]})
            assert resp.status == 403, (name, resp.status, resp.body[:200])
            assert stack.sim.ptt_on is False, name
        for name, params in managed_ptt:
            step = {"name": name, "params": params}
            resp = await _post("/api/v1/commands", step)
            assert resp.status == 409, (name, resp.status, resp.body[:200])
            resp = await _post("/api/v1/commands/batch", {"steps": [step]})
            # The batch envelope answers 200 with the step refused by the
            # dispatch (momentary PTT needs a stable WebSocket owner).
            assert resp.status == 200, (name, resp.status, resp.body[:200])
            envelope = json.loads(resp.body.decode())
            assert envelope["ok"] is False, envelope
            assert envelope["results"][0]["ok"] is False, envelope
            assert envelope["results"][0]["error"] == "unsupported_command", envelope
            assert stack.sim.ptt_on is False, name
    finally:
        await client.close()
        await _tear_down_stack(stack)


@_webrtc
async def test_api_cw_send_uses_live_remote_grant_and_primary_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_webrtc_attach_path import (  # noqa: E402
        _DcControlClient,
        _stand_up_stack,
        _tear_down_stack,
    )

    stack = await _stand_up_stack(tmp_path)
    client = _ApiClient()
    control = _DcControlClient()
    controller = stack.web._controller  # noqa: SLF001
    send = AsyncMock()
    stop = AsyncMock()
    monkeypatch.setattr(stack.radio, "send_cw_text", send)
    monkeypatch.setattr(stack.radio, "stop_cw_text", stop)
    path = "/api/v1/radio/cw/send"
    payload = {"text": "TEST"}
    try:
        dead_key = str(controller.acquire("browser")["controller_key"])
        await controller.release(dead_key)
        # HTTP signalling carries no key, so it happens before remote mode.
        await client.connect(stack.web.port)
        await client.attach(None)
        await controller.set_mode("remote")
        await control.connect(stack.web)
        grant = await client.request(
            1,
            "POST",
            "/api/v1/controller",
            headers={"content-type": "application/json"},
            body=b'{"kind":"pro"}',
        )
        assert grant.status == 201, grant.body
        key = json.loads(grant.body)["controller_key"]
        headers = {"x-rigplane-controller": key}
        body = json.dumps(payload).encode()

        for req_id, request_headers, reason in (
            (2, {}, "controller_invalid"),
            (3, {"x-rigplane-controller": "0" * 64}, "controller_invalid"),
            (4, headers, "controller_primary_required"),
        ):
            refusal = await client.request(
                req_id, "POST", path, headers=request_headers, body=body
            )
            assert refusal.status == 403, refusal.body
            assert json.loads(refusal.body)["error"] == reason
        send.assert_not_awaited()

        await control.attach(key)
        keyed = await control.command("key-cw", "ptt_on")
        assert keyed.get("ok") is True, keyed
        await await_until(
            lambda: stack.sim.ptt_on is True, timeout=10.0, description="sim keyed"
        )
        resp = await client.request(5, "POST", path, headers=headers, body=body)
        assert resp.status == 200, resp.body
        assert json.loads(resp.body) == payload
        send.assert_awaited_once_with("TEST")

        # The exception is limited to the dedicated route on the api channel.
        typed = await client.request(
            6,
            "POST",
            "/api/v1/commands",
            headers=headers,
            body=b'{"name":"send_cw_text","params":{"text":"TEST"}}',
        )
        _tx_refusal_body(typed)
        status, direct = await _http_request(
            stack.web.port,
            "POST",
            path,
            body,
            {**headers, "x-rigplane-api-channel": "true"},
        )
        assert (status, json.loads(direct)) == (
            403,
            {"error": "controller_local_required"},
        )
        stop_path = "/api/v1/radio/cw/stop"
        for req_id, stop_headers in enumerate(
            (
                {},
                {"x-rigplane-controller": dead_key},
                {"x-rigplane-controller": "0" * 64},
                headers,
            ),
            start=7,
        ):
            stop.reset_mock()
            status, http_body = await _http_request(
                stack.web.port, "POST", stop_path, headers=stop_headers
            )
            assert (status, json.loads(http_body)) == (200, {})
            stop.assert_awaited_once_with()

            stop.reset_mock()
            response = await client.request(
                req_id, "POST", stop_path, headers=stop_headers
            )
            assert (response.status, json.loads(response.body)) == (200, {})
            stop.assert_awaited_once_with()
        send.assert_awaited_once_with("TEST")
    finally:
        await client.close()
        await control.close()
        await _tear_down_stack(stack)


@_webrtc
async def test_http_cw_send_uses_the_page_owner_and_reports_a_busy_transmitter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_webrtc_attach_path import (  # noqa: E402
        _stand_up_stack,
        _tear_down_stack,
    )

    stack = await _stand_up_stack(tmp_path)
    client = _ApiClient()
    controller = stack.web._controller  # noqa: SLF001
    send = AsyncMock()
    stop = AsyncMock()
    monkeypatch.setattr(stack.radio, "send_cw_text", send)
    monkeypatch.setattr(stack.radio, "stop_cw_text", stop)
    path = "/api/v1/radio/cw/send"
    payload = b'{"text":"TEST"}'
    try:
        await client.connect(stack.web.port)
        await client.attach(None)
        refusal = await client.request(1, "POST", path, body=payload)
        assert (refusal.status, json.loads(refusal.body)) == (
            403,
            {"error": "controller_invalid"},
        )
        owner_key = str(controller.acquire("browser")["controller_key"])
        other_key = str(controller.acquire("browser")["controller_key"])
        status, reply = await _http_post_keyed(
            stack.web.port,
            "/api/v1/managed-transmit/command",
            {"operation": "transmit_on"},
            owner_key,
        )
        assert status == 202, reply
        status, reply_bytes = await _http_request(
            stack.web.port, "POST", path, payload, {"x-rigplane-controller": owner_key}
        )
        assert (status, json.loads(reply_bytes)) == (200, {"text": "TEST"})
        for headers in ({"x-rigplane-controller": other_key}, {}):
            status, reply_bytes = await _http_request(
                stack.web.port, "POST", path, payload, headers
            )
            assert status == 403, reply_bytes
            assert json.loads(reply_bytes) == {
                "error": "tx_held_by_other",
                "message": "another client is transmitting",
            }
        send.assert_awaited_once_with("TEST")
        stop_path = "/api/v1/radio/cw/stop"
        response = await client.request(2, "POST", stop_path)
        assert (response.status, json.loads(response.body)) == (200, {})
        stop.assert_awaited_once_with()

        other_headers = {"x-rigplane-controller": other_key}
        stop.reset_mock()
        status, reply_bytes = await _http_request(
            stack.web.port, "POST", stop_path, headers=other_headers
        )
        assert (status, json.loads(reply_bytes)) == (200, {})
        stop.assert_awaited_once_with()

        await controller.release(other_key)
        stop.reset_mock()
        status, reply_bytes = await _http_request(
            stack.web.port, "POST", stop_path, headers=other_headers
        )
        assert (status, json.loads(reply_bytes)) == (200, {})
        stop.assert_awaited_once_with()

        stop.reset_mock()
        response = await client.request(3, "POST", stop_path, headers=other_headers)
        assert (response.status, json.loads(response.body)) == (200, {})
        stop.assert_awaited_once_with()
    finally:
        await client.close()
        await _tear_down_stack(stack)


@_webrtc
async def test_api_tx_start_raw_transaction_refused(tmp_path: Path) -> None:
    """A non-END raw CI-V transaction over api: 403, radio not keyed."""
    from test_webrtc_attach_path import (  # noqa: E402
        _stand_up_stack,
        _tear_down_stack,
    )

    stack = await _stand_up_stack(tmp_path)
    client = _ApiClient()
    try:
        await client.connect(stack.web.port)
        await client.attach(None)
        # A harmless read frame is still transmit-capable (only an exact
        # transmission-end frame is exempt, like the control path).
        resp = await client.request(
            1,
            "POST",
            "/api/v1/civ/transaction",
            headers={"content-type": "application/json"},
            body=json.dumps({"command": 3, "expect": "data"}).encode(),
        )
        _tx_refusal_body(resp)
        assert stack.sim.ptt_on is False
    finally:
        await client.close()
        await _tear_down_stack(stack)


@_webrtc
async def test_api_tx_start_batch_steps_refused(tmp_path: Path) -> None:
    """Any TX-start batch step over api refuses the whole batch: 403."""
    from test_webrtc_attach_path import (  # noqa: E402
        _stand_up_stack,
        _tear_down_stack,
    )

    stack = await _stand_up_stack(tmp_path)
    client = _ApiClient()
    try:
        await client.connect(stack.web.port)
        await client.attach(None)
        resp = await client.request(
            1,
            "POST",
            "/api/v1/commands/batch",
            headers={"content-type": "application/json"},
            body=json.dumps(
                {"steps": [{"name": "set_tuner_status", "params": {"value": 2}}]}
            ).encode(),
        )
        _tx_refusal_body(resp)
        resp = await client.request(
            2,
            "POST",
            "/api/v1/commands/batch",
            headers={"content-type": "application/json"},
            body=json.dumps(
                {
                    "steps": [
                        {
                            "type": "raw_civ_transaction",
                            "command": 3,
                            "expect": "data",
                        }
                    ]
                }
            ).encode(),
        )
        _tx_refusal_body(resp)
        assert stack.sim.ptt_on is False
    finally:
        await client.close()
        await _tear_down_stack(stack)


@_webrtc
async def test_controller_route_ptt_style() -> None:
    """The same Core controller serves different TX capabilities by ingress."""
    wire = json.loads(
        (Path(__file__).parent / "fixtures/host-api-v3-wire.json").read_text()
    )
    server = await _stand_up_light()
    client = _ApiClient()
    path = "/api/v1/controller"
    try:
        status, body = await _http_request(
            server.port, "GET", path, headers={"x-rigplane-api-channel": "true"}
        )
        await client.connect(server.port)
        await client.attach(None)
        api = await client.request(1, "GET", path)
        assert api.status == status == 200
        for payload, expected in (
            (body, wire["controllerStatus"]),
            (api.body, wire["controllerStatusApiChannel"]),
        ):
            document = json.loads(payload)
            assert document.pop("heartbeat_trace") == {
                "active": None,
                "recent_lapses": [],
            }
            assert document == expected
    finally:
        await _tear_down(server, client)


@_webrtc
async def test_api_tx_start_managed_transmit_refused(tmp_path: Path) -> None:
    """managed transmit_on over api: 403, while force_off stays served."""
    from test_webrtc_attach_path import (  # noqa: E402
        _stand_up_stack,
        _tear_down_stack,
    )

    stack = await _stand_up_stack(tmp_path)
    client = _ApiClient()
    try:
        await client.connect(stack.web.port)
        await client.attach(None)
        resp = await client.request(
            1,
            "POST",
            "/api/v1/managed-transmit/command",
            headers={"content-type": "application/json"},
            body=json.dumps({"operation": "transmit_on"}).encode(),
        )
        wire = json.loads(
            (Path(__file__).parent / "fixtures/host-api-v3-wire.json").read_text()
        )
        assert _tx_refusal_body(resp) == wire["controllerTxRefusal"]
        assert stack.sim.ptt_on is False
        resp = await client.request(
            2,
            "POST",
            "/api/v1/managed-transmit/command",
            headers={"content-type": "application/json"},
            body=json.dumps({"operation": "force_off"}).encode(),
        )
        assert resp.status in (202, 409), (resp.status, resp.body[:200])
        assert stack.sim.ptt_on is False
    finally:
        await client.close()
        await _tear_down_stack(stack)


@_webrtc
async def test_api_transmission_end_stays_served(tmp_path: Path) -> None:
    """TX-end bodies over api pass the refusal and reach shared dispatch.

    Servable ends (raw END frame, ``send_civ`` END single and batch, CW
    stop) answer 200. Managed momentary PTT (``ptt_off``) is websocket-only
    by design — over HTTP it answers 409 — so here it must answer the
    dispatch's 409, proving the refusal let it through instead of 403ing.
    """
    from test_webrtc_attach_path import (  # noqa: E402
        _stand_up_stack,
        _tear_down_stack,
    )

    stack = await _stand_up_stack(tmp_path)
    client = _ApiClient()
    try:
        await client.connect(stack.web.port)
        await client.attach(None)
        # TX-end execution mirrors HTTP: it acts as the controller session,
        # so acquire one first (like a browser would) and present it.
        grant = await client.request(
            1,
            "POST",
            "/api/v1/controller",
            headers={"content-type": "application/json"},
            body=json.dumps({"kind": "pro"}).encode(),
        )
        assert grant.status == 201, (grant.status, grant.body[:200])
        key = json.loads(grant.body.decode())["controller_key"]

        async def _post(req_id: int, path: str, payload: dict[str, Any]) -> _Response:
            return await client.request(
                req_id,
                "POST",
                path,
                headers={
                    "content-type": "application/json",
                    "x-rigplane-controller": key,
                },
                body=json.dumps(payload).encode(),
            )

        # Under managed TX authority the dispatch itself refuses raw
        # TX-family transactions (even END frames) with its own code — the
        # point is the refusal passes them through (not 403
        # controller_tx_unsupported) and the dispatch answers as over HTTP.
        resp = await _post(
            2,
            "/api/v1/civ/transaction",
            {"command": 28, "sub": 0, "data": "00", "expect": "none"},
        )
        assert resp.status == 403, (resp.status, resp.body[:200])
        assert json.loads(resp.body.decode())["error"] == "managed_tx_refused"
        # Typed send_civ is TX-family too: under managed authority the
        # dispatch refuses even END frames with its own code — again the
        # point is pass-through, not our 403.
        end_civ = {
            "name": "send_civ",
            "params": {"command": 28, "sub": 0, "data": "00"},
        }
        resp = await _post(3, "/api/v1/commands", end_civ)
        assert resp.status == 403, (resp.status, resp.body[:200])
        assert json.loads(resp.body.decode())["error"] == "managed_tx_refused"
        resp = await _post(4, "/api/v1/commands/batch", {"steps": [end_civ]})
        assert resp.status == 200, (resp.status, resp.body[:200])
        batch_obj = json.loads(resp.body.decode())
        assert batch_obj["results"][0]["ok"] is False, batch_obj
        assert batch_obj["results"][0]["error"] == "managed_tx_refused", batch_obj
        # A neutral typed command executes: tuner off is served 200.
        resp = await _post(
            5,
            "/api/v1/commands",
            {"name": "set_tuner_status", "params": {"value": 0}},
        )
        assert resp.status == 200, (resp.status, resp.body[:200])
        # CW stop with nothing playing is rejected by the radio itself —
        # over HTTP identically. Parity with the HTTP lane proves the
        # refusal passed it through instead of deciding.
        resp = await _post(6, "/api/v1/radio/cw/stop", {})
        http_status, http_body = await _http_post_keyed(
            stack.web.port, "/api/v1/radio/cw/stop", {}, key
        )
        assert resp.status == http_status, (resp.status, resp.body[:200])
        assert json.loads(resp.body.decode()) == json.loads(http_body)
        # Managed momentary PTT never serves over HTTP (409): the point is
        # the refusal passes it to the dispatch (not 403) and the dispatch
        # answers exactly as it would over HTTP.
        resp = await _post(7, "/api/v1/commands", {"name": "ptt_off", "params": {}})
        assert resp.status == 409, (resp.status, resp.body[:200])
        assert json.loads(resp.body.decode())["error"] != "controller_tx_unsupported"
        resp = await _post(
            8,
            "/api/v1/commands/batch",
            {"steps": [{"name": "ptt_off", "params": {}}]},
        )
        assert resp.status != 403, (resp.status, resp.body[:200])
        assert stack.sim.ptt_on is False
    finally:
        await client.close()
        await _tear_down_stack(stack)


def test_api_tx_classification_sweeps_route_table() -> None:
    """Every route table entry stays reachable; TX bodies classify by content.

    The sweep pins the P0 rule: routing reachability follows the router's
    own ``API_ROUTE_TABLE`` (no blanket exclusions), while transmit-capable
    bodies — single commands, every batch step, CW send, raw transactions,
    managed transmit_on — refuse with the controller code. Transmission-end
    bodies and neutral requests pass through to the shared dispatch.
    """
    from rigplane.web import api_channel as api_mod
    from rigplane.web import web_routing
    from rigplane.web.web_routing import api_channel_tx_refusal

    for route in web_routing.API_ROUTE_TABLE:
        if route.path.startswith(api_mod.API_CHANNEL_SIGNALLING_PREFIX):
            continue  # pinned unreachable by the signalling-route test below
        methods = (
            route.methods
            if route.methods is not None
            else ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
        )
        for method in methods:
            assert api_mod.api_path_allowed(method, route.path), (method, route.path)
    assert not api_mod.api_path_allowed("POST", "/api/v1/nonexistent")

    tx = "controller_tx_unsupported"
    # Single commands.
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands",
            {"name": "send_cw_text", "params": {"text": "hi"}},
        )
        == tx
    )
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands",
            {"name": "set_tuner_status", "params": {"value": 2}},
        )
        == tx
    )
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands",
            {"name": "set_vox", "params": {"on": True}},
        )
        == tx
    )
    assert (
        api_channel_tx_refusal(
            "POST", "/api/v1/commands", {"name": "transmit_on", "params": {}}
        )
        == tx
    )
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands",
            {"name": "send_civ", "params": {"command": 3}},
        )
        == tx
    )
    # Transmission ends pass through.
    assert (
        api_channel_tx_refusal(
            "POST", "/api/v1/commands", {"name": "ptt_off", "params": {}}
        )
        is None
    )
    assert (
        api_channel_tx_refusal(
            "POST", "/api/v1/commands", {"name": "ptt", "params": {"state": False}}
        )
        is None
    )
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands",
            {"name": "send_civ", "params": {"command": 28, "sub": 0, "data": "00"}},
        )
        is None
    )
    # Neutral and malformed bodies pass through to the shared dispatch.
    assert (
        api_channel_tx_refusal(
            "POST", "/api/v1/commands", {"name": "set_af_level", "params": {}}
        )
        is None
    )
    assert api_channel_tx_refusal("POST", "/api/v1/commands", {"name": "nope"}) is None
    assert api_channel_tx_refusal("POST", "/api/v1/commands", None) is None
    # Batch: any TX-start step refuses the whole batch.
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands/batch",
            {"steps": [{"name": "ptt_off", "params": {}}]},
        )
        is None
    )
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands/batch",
            {"steps": [{"name": "set_tuner_status", "params": {"value": 2}}]},
        )
        == tx
    )
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands/batch",
            {
                "steps": [
                    {"name": "ptt_off", "params": {}},
                    {"name": "send_cw_text", "params": {"text": "hi"}},
                ]
            },
        )
        == tx
    )
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands/batch",
            {
                "steps": [
                    {
                        "type": "raw_civ_transaction",
                        "command": 3,
                        "expect": "data",
                    }
                ]
            },
        )
        == tx
    )
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/commands/batch",
            {
                "steps": [
                    {
                        "type": "raw_civ_transaction",
                        "command": 28,
                        "sub": 0,
                        "data": "00",
                        "expect": "none",
                    }
                ]
            },
        )
        is None
    )
    assert api_channel_tx_refusal("POST", "/api/v1/commands/batch", None) is None
    # Dedicated CW routes reach the shared controller gate.
    assert (
        api_channel_tx_refusal("POST", "/api/v1/radio/cw/send", {"text": "hi"}) is None
    )
    assert api_channel_tx_refusal("POST", "/api/v1/radio/cw/stop", {}) is None
    assert api_channel_tx_refusal("POST", "/api/v1/radio/cw/send", None) is None
    # Raw transactions: only exact transmission-end frames pass.
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/civ/transaction",
            {"command": 3, "expect": "data"},
        )
        == tx
    )
    assert (
        api_channel_tx_refusal(
            "POST",
            "/api/v1/civ/transaction",
            {"command": 28, "sub": 0, "data": "00", "expect": "none"},
        )
        is None
    )
    assert api_channel_tx_refusal("POST", "/api/v1/civ/transaction", None) is None
    # Managed transmit: transmit_on keys, force_off ends.
    assert (
        api_channel_tx_refusal(
            "POST", "/api/v1/managed-transmit/command", {"operation": "transmit_on"}
        )
        == tx
    )
    assert (
        api_channel_tx_refusal(
            "POST", "/api/v1/managed-transmit/command", {"operation": "force_off"}
        )
        is None
    )
    # Non-TX routes never classify.
    assert api_channel_tx_refusal("GET", "/api/v1/info", None) is None
    assert api_channel_tx_refusal("POST", "/api/v1/controller", None) is None

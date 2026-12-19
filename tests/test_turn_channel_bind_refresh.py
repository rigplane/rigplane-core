"""Exercise aioice TURN recovery against a scripted loopback responder."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from rigplane.testing.timing import VirtualClock, await_until

aioice_stun: Any = pytest.importorskip("aioice.stun", reason="aioice not installed")
aioice_turn: Any = pytest.importorskip("aioice.turn", reason="aioice not installed")

from rigplane.web.transport.ice_gathering import (  # noqa: E402
    TURN_ALLOCATION_LOST,
    TURN_CREDENTIALS_EXPIRED,
    TURN_RECOVERY_TIMEOUT_S,
    IceServer,
    TurnAllocationError,
    install_ice_gathering_policy,
)

from rigplane.web.transport.webrtc_contract import (  # noqa: E402
    IceCandidateInit,
    WebRtcSessionEnded,
)

_REALM = "test-realm"
_PEER: tuple[str, int] = ("192.0.2.1", 9999)  # TEST-NET-1: bound, never contacted
_OP_TIMEOUT_S = 10.0
_ERROR_REASONS = {401: "Unauthorized", 437: "Allocation Mismatch", 438: "Stale Nonce"}


def _fresh_nonce(double: "_TurnDouble") -> bytes:
    double._nonce_seq += 1
    return f"nonce-{double._nonce_seq}".encode("ascii")


def _error(
    method: Any, transaction_id: bytes, code: int, reason: str, nonce: bytes | None
) -> Any:
    attributes: dict[str, Any] = {"ERROR-CODE": (code, reason), "REALM": _REALM}
    if nonce is not None:
        attributes["NONCE"] = nonce
    return aioice_stun.Message(
        message_method=method,
        message_class=aioice_stun.Class.ERROR,
        transaction_id=transaction_id,
        attributes=attributes,
    )


class _TurnDouble(asyncio.DatagramProtocol):
    """Scripted TURN responder that records the packet trace across a PoP move."""

    def __init__(self, bind_errors: list[int]) -> None:
        self._bind_errors = list(bind_errors)
        self._nonce_seq = 0
        self._allocated = False
        self._bind_error_no = 0
        self.allocations = 0
        self.refreshes = 0
        self.deletions = 0
        self.refresh_errors: list[int] = []
        self.drop_binds = False
        self.relay_port = 19999
        self.channel_data: list[bytes] = []
        self.drop_nonce_on_error: set[int] = set()
        self.requests: list[tuple[str, bool, bool, bytes | None]] = []
        self.bound_peers: list[tuple[str, int]] = []
        self.bind_nonces: list[bytes] = []
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if aioice_turn.is_channel_data(data):
            self.channel_data.append(data[4:])
            return
        request = aioice_stun.parse_message(data)
        attrs = request.attributes
        self.requests.append(
            (
                request.message_method.name,
                "USERNAME" in attrs,
                "MESSAGE-INTEGRITY" in attrs,
                attrs.get("NONCE"),
            )
        )
        assert self.transport is not None
        if request.message_method == aioice_stun.Method.ALLOCATE:
            if "USERNAME" not in attrs:
                response = _error(
                    request.message_method,
                    request.transaction_id,
                    401,
                    "Unauthorized",
                    _fresh_nonce(self),
                )
            elif self._allocated:
                response = _error(
                    request.message_method,
                    request.transaction_id,
                    437,
                    "Allocation Mismatch",
                    None,
                )
            else:
                self._allocated = True
                self.allocations += 1
                response = aioice_stun.Message(
                    message_method=request.message_method,
                    message_class=aioice_stun.Class.RESPONSE,
                    transaction_id=request.transaction_id,
                    attributes={
                        "XOR-MAPPED-ADDRESS": addr,
                        "XOR-RELAYED-ADDRESS": ("127.0.0.1", self.relay_port),
                        "LIFETIME": 600,
                    },
                )
        elif request.message_method == aioice_stun.Method.CHANNEL_BIND:
            self.bound_peers.append(attrs["XOR-PEER-ADDRESS"])
            if self.drop_binds:
                return
            if self._bind_errors:
                self._bind_error_no += 1
                code = self._bind_errors.pop(0)
                reason = _ERROR_REASONS.get(code, "Forbidden")
                nonce = (
                    None
                    if code == 437 or self._bind_error_no in self.drop_nonce_on_error
                    else _fresh_nonce(self)
                )
                if nonce is not None:
                    self.bind_nonces.append(nonce)
                response = _error(
                    request.message_method,
                    request.transaction_id,
                    code,
                    reason,
                    nonce,
                )
            else:
                response = aioice_stun.Message(
                    message_method=request.message_method,
                    message_class=aioice_stun.Class.RESPONSE,
                    transaction_id=request.transaction_id,
                    attributes={},
                )
        elif attrs["LIFETIME"] and self.refresh_errors:
            code = self.refresh_errors.pop(0)
            response = _error(
                request.message_method,
                request.transaction_id,
                code,
                _ERROR_REASONS[code],
                None if code == 437 else _fresh_nonce(self),
            )
        else:
            lifetime = attrs["LIFETIME"]
            if lifetime:
                self.refreshes += 1
            else:
                self.deletions += 1
            if self._allocated:
                self._allocated = bool(lifetime)
                response = aioice_stun.Message(
                    message_method=request.message_method,
                    message_class=aioice_stun.Class.RESPONSE,
                    transaction_id=request.transaction_id,
                    attributes={"LIFETIME": lifetime},
                )
            else:
                response = _error(
                    request.message_method,
                    request.transaction_id,
                    437,
                    _ERROR_REASONS[437],
                    None,
                )
        # aioice authenticates responses to authenticated TURN requests.
        if "MESSAGE-INTEGRITY" in attrs:
            response.add_message_integrity(
                aioice_turn.make_integrity_key(attrs["USERNAME"], _REALM, "pw")
            )
        self.transport.sendto(bytes(response), addr)

    def binds(self) -> list[tuple[str, bool, bool, bytes | None]]:
        """The recorded CHANNEL_BIND requests, in order."""
        return [rec for rec in self.requests if rec[0] == "CHANNEL_BIND"]

    def move_pop(self, code: int, *, refresh: bool) -> None:
        self._allocated = False
        errors = self.refresh_errors if refresh else self._bind_errors
        errors.extend([code] if code == 437 else [438, code])


class _StalledTurnStream(asyncio.Transport):
    """Carry TURN over an in-memory stream whose graceful close never completes."""

    def __init__(self, protocol: asyncio.Protocol, relay: _TurnDouble) -> None:
        self.protocol = protocol
        self.relay = relay
        self.loop = asyncio.get_running_loop()
        self.close_calls = 0
        self.abort_calls = 0
        self.disconnected = False

    def write(self, data: bytes) -> None:
        self.loop.call_soon(self.relay.datagram_received, data, ("127.0.0.1", 12345))

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.relay.deletions:
            self.loop.call_later(0.25, self.protocol.data_received, data)
        else:
            self.loop.call_soon(self.protocol.data_received, data)

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        if name == "peername":
            return ("127.0.0.1", 3478)
        return default

    def is_closing(self) -> bool:
        return self.close_calls > 0 or self.disconnected

    def close(self) -> None:
        self.close_calls += 1

    def abort(self) -> None:
        self.abort_calls += 1
        self.finish_close()

    def finish_close(self) -> None:
        if not self.disconnected:
            self.disconnected = True
            self.loop.call_soon(self.protocol.connection_lost, None)


async def _double_with(bind_errors: list[int]) -> _TurnDouble:
    """A fresh double bound to an ephemeral loopback port."""
    loop = asyncio.get_running_loop()
    double = _TurnDouble(bind_errors=bind_errors)
    await loop.create_datagram_endpoint(lambda: double, local_addr=("127.0.0.1", 0))
    return double


@contextlib.asynccontextmanager
async def _allocated(double: _TurnDouble) -> AsyncIterator[Any]:
    """Own a client allocated against ``double``; both endpoints close on exit.

    MOR-4704: the client's transport is closed by ``delete()`` and the
    responder's with it, whether the block returns or raises, and after an
    allocation that fails before there is a client to delete.
    """
    loop = asyncio.get_running_loop()
    assert double.transport is not None
    port = double.transport.get_extra_info("sockname")[1]
    client: Any = None
    try:
        _, client = await loop.create_datagram_endpoint(
            lambda: aioice_turn.TurnClientUdpProtocol(
                ("127.0.0.1", port),
                username="user",
                password="pw",
                lifetime=600,
                channel_refresh_time=500,
            ),
            remote_addr=("127.0.0.1", port),
        )
        async with asyncio.timeout(_OP_TIMEOUT_S):
            await client.connect()
        yield client
    finally:
        if client is not None:
            await _teardown(client)
        if double.transport is not None:
            double.transport.close()


async def _teardown(client: Any) -> None:
    """Delete the allocation, which closes the client's own transport."""
    with contextlib.suppress(Exception):
        async with asyncio.timeout(_OP_TIMEOUT_S):
            await client.delete()


@pytest.mark.parametrize("code", [401, 438])
async def test_channel_bind_recovers_after_one_nonce_refresh(code: int) -> None:
    install_ice_gathering_policy()
    double = await _double_with([code])
    async with _allocated(double) as client:
        async with asyncio.timeout(_OP_TIMEOUT_S):
            await client.channel_bind(0x4000, _PEER)
    binds = double.binds()
    assert len(binds) == 2
    assert all(username and integrity for _, username, integrity, _ in binds)
    assert binds[1][3] == double.bind_nonces[0]


@pytest.mark.timeout(15)
async def test_silent_queued_binds_share_one_deadline(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_ice_gathering_policy()
    double = await _double_with([])
    queued_peer = (_PEER[0], _PEER[1] + 1)
    async with _allocated(double) as client, asyncio.TaskGroup() as group:
        first_response = asyncio.Event()
        release_response = asyncio.Event()
        request = client.request

        async def delay_first_response(message: Any) -> Any:
            result = await request(message)
            if message.attributes.get("XOR-PEER-ADDRESS") == _PEER:
                first_response.set()
                await release_response.wait()
            return result

        async def bind_queued_peer() -> None:
            with pytest.raises(TurnAllocationError, match=TURN_ALLOCATION_LOST):
                await client.channel_bind(0x4001, queued_peer)

        monkeypatch.setattr(client, "request", delay_first_response)
        binding = group.create_task(client.channel_bind(0x4000, _PEER))
        await await_until(first_response.is_set)
        await virtual_clock.elapse(0.25)
        queued = group.create_task(bind_queued_peer())
        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S - 0.5)
        assert double.bound_peers == [_PEER]
        double.drop_binds = True
        release_response.set()
        await await_until(lambda: queued_peer in double.bound_peers)
        assert binding.done()
        binding.result()
        assert not queued.done()

        await virtual_clock.elapse(0.25)
        assert queued.done()
        queued.result()
        await await_until(lambda: double.deletions == 1)
        assert not client.transactions
        assert double.channel_data == []


@pytest.mark.timeout(15)
async def test_turn_delete_drains_sends_before_deleting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_ice_gathering_policy()
    double = await _double_with([])
    async with _allocated(double) as client, asyncio.TaskGroup() as group:
        double.drop_binds = True
        binding = group.create_task(client.send_data(b"binding", _PEER))
        await await_until(lambda: len(double.binds()) == 1)
        queued = group.create_task(client.send_data(b"queued", _PEER))
        await await_until(lambda: client.peer_connect_waiters.get(_PEER))

        request_with_retry = client.request_with_retry

        async def observe_delete(request: Any) -> Any:
            if request.attributes.get("LIFETIME") == 0:
                assert binding.cancelled() and queued.cancelled()
                assert not client.transactions
            return await request_with_retry(request)

        monkeypatch.setattr(client, "request_with_retry", observe_delete)
        async with asyncio.timeout(_OP_TIMEOUT_S):
            await client.delete()
        assert double.deletions == 1
        assert double.channel_data == []


@pytest.mark.timeout(15)
@pytest.mark.parametrize(
    "url", ["turns:127.0.0.1:3478", "turn:127.0.0.1:3478?transport=tcp"]
)
async def test_stalled_turn_stream_aborts_at_recovery_deadline(
    url: str, virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    aiortc = pytest.importorskip("aiortc")
    aioice_ice = pytest.importorskip("aioice.ice")
    from rigplane.web.server import WebConfig, WebServer
    from rigplane.web.transport.webrtc_session import WebRtcSessionManager

    install_ice_gathering_policy()
    monkeypatch.setattr(aioice_ice, "get_host_addresses", lambda **_: [])
    relay = _TurnDouble([])
    streams: list[_StalledTurnStream] = []

    async def create_stream(
        factory: Callable[[], asyncio.Protocol], **kwargs: Any
    ) -> tuple[asyncio.Transport, asyncio.Protocol]:
        assert bool(kwargs["ssl"]) == url.startswith("turns:")
        protocol = factory()
        stream = _StalledTurnStream(protocol, relay)
        relay.connection_made(stream)
        protocol.connection_made(stream)
        streams.append(stream)
        return stream, protocol

    offerer = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
    server = WebServer(None, WebConfig(webrtc_enabled=True))
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        server, "broadcast_event", lambda name, data: events.append((name, data))
    )
    manager = WebRtcSessionManager(None, server, "test")
    try:
        offerer.createDataChannel("control")
        offer = await offerer.createOffer()
        monkeypatch.setattr(
            asyncio.get_running_loop(), "create_connection", create_stream
        )
        answer = await manager.negotiate(
            offer.sdp,
            "offer",
            [IceServer(urls=[url], username="user", credential="pw")],
            correlation_id="stalled-turn",
        )
        assert "typ relay" in answer["sdp"]
        (stream,) = streams
        relay.move_pop(437, refresh=True)
        await virtual_clock.elapse(500)
        assert relay.deletions == 1
        assert stream.close_calls == 0

        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S - 0.125)
        assert stream.close_calls == 1
        assert stream.abort_calls == 0
        assert events == []

        await virtual_clock.elapse(0.125)
        assert stream.abort_calls == 1
        [(name, payload)] = events
        assert name == "webrtc_session_ended"
        ended = WebRtcSessionEnded.from_json(payload)
        assert ended.correlation_id == "stalled-turn"
        assert ended.reason == TURN_ALLOCATION_LOST
        assert not ended.ever_connected
        assert await manager.close_all() == []
        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S)
        assert stream.abort_calls == len(events) == 1
    finally:
        for stream in streams:
            stream.finish_close()
        await manager.close_all()
        await offerer.close()


@pytest.mark.timeout(15)
@pytest.mark.parametrize("refresh", [False, True], ids=["channel-bind", "refresh"])
@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (401, TURN_CREDENTIALS_EXPIRED),
        (437, TURN_ALLOCATION_LOST),
        (438, TURN_ALLOCATION_LOST),
    ],
)
async def test_turn_pop_move_ends_correlated_session(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    refresh: bool,
    code: int,
    reason: str,
) -> None:
    aiortc = pytest.importorskip("aiortc")
    aioice_ice = pytest.importorskip("aioice.ice")
    from rigplane.web.server import WebConfig, WebServer
    from rigplane.web.transport.webrtc_session import WebRtcSessionManager

    double = await _double_with([])
    assert double.transport is not None
    server = WebServer(None, WebConfig(webrtc_enabled=True))
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        server, "broadcast_event", lambda name, data: events.append((name, data))
    )
    manager = WebRtcSessionManager(None, server, "test")
    monkeypatch.setattr(aioice_ice, "get_host_addresses", lambda **_: [])
    caplog.set_level("INFO", logger="rigplane.web.transport.ice_gathering")

    clients: list[Any] = []
    refresh_tasks: list[asyncio.Task[None]] = []
    send_tasks: set[asyncio.Task[None]] = set()
    connect = aioice_turn.TurnClientUdpProtocol.connect
    send_data = aioice_turn.TurnClientUdpProtocol.send_data

    async def observe_connect(client: Any) -> Any:
        address = await connect(client)
        clients.append(client)
        refresh_tasks.append(client.refresh_task)
        return address

    async def observe_send(client: Any, data: bytes, addr: tuple[str, int]) -> None:
        task = asyncio.current_task()
        assert task is not None
        send_tasks.add(task)
        await send_data(client, data, addr)

    monkeypatch.setattr(aioice_turn.TurnClientUdpProtocol, "connect", observe_connect)
    monkeypatch.setattr(aioice_turn.TurnClientUdpProtocol, "send_data", observe_send)

    offerer = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
    try:
        offerer.createDataChannel("control")
        offer = await offerer.createOffer()
        tasks_before = asyncio.all_tasks()
        port = double.transport.get_extra_info("sockname")[1]
        ice = [
            IceServer(urls=[f"turn:127.0.0.1:{port}"], username="user", credential="pw")
        ]
        answer = await manager.negotiate(
            offer.sdp, "offer", ice, correlation_id="pop-move"
        )
        assert "typ relay" in answer["sdp"]
        assert len(clients) == 1
        assert events == []
        double.move_pop(code, refresh=refresh)
        if refresh:
            await virtual_clock.elapse(500)
        else:
            for offset in (0, 1, 2):
                await manager.add_ice_candidate(
                    answer["sessionId"],
                    IceCandidateInit(
                        candidate=f"candidate:{offset} 1 udp 2130706431 "
                        f"{_PEER[0]} {_PEER[1] + offset} typ host",
                        sdpMid="0",
                    ),
                )
            await virtual_clock.elapse(0.1)
        await await_until(lambda: events, description="terminal event after relay loss")
        # Allow a paced ICE check that saw the peer close to leave its timer.
        await virtual_clock.elapse(0.1)
        assert manager.active_session_ids == []
        assert [
            (name, data["correlation_id"], data["reason"], data["ever_connected"])
            for name, data in events
        ] == [("webrtc_session_ended", "pop-move", reason, False)]
        assert double.allocations == 1
        assert sum(method == "ALLOCATE" for method, *_ in double.requests) == 2
        assert double.deletions == 1
        assert clients[0].transport.is_closing()
        assert not clients[0].transactions
        assert all(task.done() for task in [*refresh_tasks, *send_tasks])
        assert not (asyncio.all_tasks() - tasks_before)
        await manager.close_all()
        assert len(events) == double.deletions == 1
        records = [
            record for record in caplog.records if record.msg.startswith("webrtc.turn.")
        ]
        assert [record.msg for record in records] == [
            *(["webrtc.turn.nonce_retry"] if code != 437 else []),
            "webrtc.turn.allocation_lost",
            "webrtc.turn.allocation_delete",
        ]
    finally:
        await manager.close_all()
        await offerer.close()
        double.transport.close()


async def test_channel_bind_403_is_not_retried() -> None:
    """A non-recoverable error passes straight through: no refresh, no loop."""
    install_ice_gathering_policy()
    double = await _double_with([403])
    async with _allocated(double) as client:
        with pytest.raises(aioice_stun.TransactionFailed):
            async with asyncio.timeout(_OP_TIMEOUT_S):
                await client.channel_bind(0x4000, _PEER)
    assert len(double.binds()) == 1


async def test_channel_bind_401_without_nonce_is_not_retried() -> None:
    """A 401 without NONCE ends the allocation without a rebind."""
    install_ice_gathering_policy()
    double = await _double_with([401])
    double.drop_nonce_on_error = {1}
    async with _allocated(double) as client:
        with pytest.raises(TurnAllocationError, match=TURN_ALLOCATION_LOST):
            async with asyncio.timeout(_OP_TIMEOUT_S):
                await client.channel_bind(0x4000, _PEER)
    assert len(double.binds()) == 1


async def test_teardown_closes_both_endpoint_transports() -> None:
    """MOR-4704: leaving the block closes the client's and the responder's
    transports instead of leaving them to garbage collection."""
    double = await _double_with([])
    async with _allocated(double) as client:
        client_transport = client.transport
    assert double.transport is not None
    assert double.transport.is_closing()
    assert client_transport.is_closing()

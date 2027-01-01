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
aioice_ice: Any = pytest.importorskip("aioice.ice", reason="aioice not installed")

from rigplane.web.transport import ice_gathering  # noqa: E402
from rigplane.web.transport.ice_gathering import (  # noqa: E402
    TURN_ALLOCATION_LOST,
    TURN_CREDENTIALS_EXPIRED,
    TURN_RECOVERY_TIMEOUT_S,
    TurnAllocationError,
    IceServer,
    TurnFailureReason,
    _TurnPeerRefused,
    apply_ice_gathering_policy,
    install_ice_gathering_policy,
)

_REALM = "test-realm"
_PEER: tuple[str, int] = ("192.0.2.1", 9999)  # TEST-NET-1: bound, never contacted
_OP_TIMEOUT_S = 10.0
# aioice repeats one unanswered request 6 times: 0.5 + 1 + ... + 32 s.
_TRANSACTION_S = 64.0
_ERROR_REASONS = {401: "Unauthorized", 437: "Allocation Mismatch", 438: "Stale Nonce"}
_ICE_LOGGER = "rigplane.web.transport.ice_gathering"


def _diagnostic_lines(caplog: pytest.LogCaptureFixture, event: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == _ICE_LOGGER and record.getMessage().split(" ", 1)[0] == event
    ]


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
        self.drop_refreshes = False
        self.held_bind_response: (
            asyncio.Future[tuple[bytes, tuple[str, int]]] | None
        ) = None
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
        elif attrs["LIFETIME"] and self.drop_refreshes:
            return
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
        packet = bytes(response)
        if (
            request.message_method == aioice_stun.Method.CHANNEL_BIND
            and self.held_bind_response is not None
        ):
            if not self.held_bind_response.done():
                self.held_bind_response.set_result((packet, addr))
            return
        self.transport.sendto(packet, addr)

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


def _turn_server(double: _TurnDouble) -> tuple[str, int]:
    assert double.transport is not None
    return double.transport.get_extra_info("sockname")


def _relay_only_connection(double: _TurnDouble) -> Any:
    return aioice_ice.Connection(
        ice_controlling=True,
        transport_policy=aioice_ice.TransportPolicy.RELAY,
        turn_server=_turn_server(double),
        turn_username="user",
        turn_password="pw",
    )


def _remote_candidate() -> Any:
    return aioice_ice.Candidate(
        foundation="peer",
        component=1,
        transport="udp",
        priority=2130706431,
        host=_PEER[0],
        port=_PEER[1],
        type="host",
    )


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


@pytest.mark.parametrize(("tls", "port"), [(False, 3478), (True, 443)])
async def test_turn_stream_attempt_logs_before_socket_failure(
    tls: bool,
    port: int,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_ice_gathering_policy()
    caplog.set_level("INFO", logger=_ICE_LOGGER)
    connection = aioice_ice.Connection(
        ice_controlling=True,
        transport_policy=aioice_ice.TransportPolicy.RELAY,
        turn_server=("turn.example.invalid", port),
        turn_username="private-turn-user",
        turn_password="private-turn-password",
        turn_ssl=tls,
        turn_transport="tcp",
    )
    transport = "tls" if tls else "tcp"
    expected = [f"webrtc.turn.allocate transport={transport} port={port}"]
    attempts: list[tuple[str, int, bool, list[str]]] = []

    async def fail_stream(
        factory: Callable[[], Any], *, host: str, port: int, ssl: bool
    ) -> Any:
        attempts.append(
            (host, port, ssl, _diagnostic_lines(caplog, "webrtc.turn.allocate"))
        )
        raise OSError(f"Could not connect to {host}")

    monkeypatch.setattr(asyncio.get_running_loop(), "create_connection", fail_stream)
    try:
        await connection.gather_candidates()
        assert connection.local_candidates == []
    finally:
        await connection.close()
    assert attempts == [("turn.example.invalid", port, tls, expected)]
    assert _diagnostic_lines(caplog, "webrtc.turn.allocate") == expected


@pytest.mark.parametrize("broken_logger", [False, True])
async def test_selected_relay_pair_is_logged_once_without_addresses(
    broken_logger: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_ice_gathering_policy()
    caplog.set_level("INFO", logger=_ICE_LOGGER)
    if broken_logger:

        def fail_log(record: Any) -> None:
            raise RuntimeError("diagnostic sink failed")

        monkeypatch.setattr(ice_gathering.logger, "handle", fail_log)
    double = await _double_with([])
    connection = _relay_only_connection(double)
    try:
        await connection.gather_candidates()
        (local,) = connection.local_candidates
        await connection.add_remote_candidate(_remote_candidate())
        connection.set_selected_pair(1, local.foundation, "peer")
        # The same pair again is no new line; a changed pair is one more.
        # A logging failure never reaches the caller.
        ice_gathering._log_selected_pair(connection)  # noqa: SLF001
        ice_gathering._log_selected_pair(connection)  # noqa: SLF001
        other = _remote_candidate()
        other.foundation, other.type, other.port = "other", "relay", _PEER[1] + 1
        await connection.add_remote_candidate(other)
        connection.set_selected_pair(1, local.foundation, "other")
        ice_gathering._log_selected_pair(connection)  # noqa: SLF001
    finally:
        monkeypatch.undo()
        await connection.close()
        if double.transport is not None:
            double.transport.close()
    lines = _diagnostic_lines(caplog, "webrtc.ice.selected")
    assert lines == (
        []
        if broken_logger
        else [
            "webrtc.ice.selected local=relay remote=host",
            "webrtc.ice.selected local=relay remote=relay",
        ]
    )
    host, port = _PEER
    assert not any(host in line or str(port) in line for line in lines)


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
            with pytest.raises(_TurnPeerRefused):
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
        assert double.deletions == 0
        assert not client.transactions
        assert double.channel_data == []
        double.drop_binds = False
        await client.channel_bind(0x4001, queued_peer)
        assert double.bound_peers.count(queued_peer) == 2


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
@pytest.mark.parametrize("late", [False, True], ids=["checking", "direct-nominated"])
async def test_channel_bind_refusal_keeps_direct_session_open(
    late: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    aiortc = pytest.importorskip("aiortc")
    from rigplane.web.server import WebConfig, WebServer
    from rigplane.web.transport.webrtc_session import WebRtcSessionManager

    caplog.set_level("INFO", logger=_ICE_LOGGER)
    server = WebServer(None, WebConfig(webrtc_enabled=True))
    manager = WebRtcSessionManager(None, server, "test")
    monkeypatch.setattr(aioice_ice, "get_host_addresses", lambda **_: ["127.0.0.1"])
    callbacks: list[TurnFailureReason] = []

    def observe_policy(
        policy: Any, *, on_turn_failure: Callable[[TurnFailureReason], None]
    ) -> contextlib.AbstractContextManager[None]:
        def record_failure(reason: TurnFailureReason) -> None:
            callbacks.append(reason)
            on_turn_failure(reason)

        return apply_ice_gathering_policy(policy, on_turn_failure=record_failure)

    monkeypatch.setattr(ice_gathering, "apply_ice_gathering_policy", observe_policy)
    double = await _double_with([401])
    double.drop_nonce_on_error = {1}
    bind_response = asyncio.get_running_loop().create_future()
    double.held_bind_response = bind_response
    offerer = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
    try:
        async with asyncio.timeout(_OP_TIMEOUT_S):
            offerer.createDataChannel("control")
            await offerer.setLocalDescription(await offerer.createOffer())
            host, port = _turn_server(double)
            ice = [
                IceServer(
                    urls=[f"turn:{host}:{port}"], username="user", credential="pw"
                )
            ]
            answer = await manager.negotiate(offerer.localDescription.sdp, "offer", ice)
            session_id = answer["sessionId"]
            answerer = manager._sessions[session_id].pc  # noqa: SLF001
            connection = answerer.sctp.transport.transport._connection  # noqa: SLF001
            answer_sdp = aiortc.RTCSessionDescription(sdp=answer["sdp"], type="answer")
            connected = asyncio.Event()

            @answerer.on("connectionstatechange")
            def on_state() -> None:
                if answerer.connectionState == "connected":
                    connected.set()

            # The controlling peer has gathered, but cannot nominate until
            # it receives the answer. The responder holds the actual 401.
            packet, addr = await bind_response
            assert answerer.iceConnectionState == "checking"
            assert not connection._nominated  # noqa: SLF001
            if late:
                await offerer.setRemoteDescription(answer_sdp)
                await connected.wait()
                assert connection._nominated[1].local_candidate.type == "host"  # noqa: SLF001

            assert double.transport is not None
            double.transport.sendto(packet, addr)
            refusal = await await_until(
                lambda: _diagnostic_lines(caplog, "webrtc.turn.peer_refused")
            )
            assert callbacks == []
            assert double.deletions == 0
            assert refusal == [
                "webrtc.turn.peer_refused method=CHANNEL_BIND error_code=401"
            ]

            if not late:
                await offerer.setRemoteDescription(answer_sdp)
                await connected.wait()
            assert connection._nominated[1].local_candidate.type == "host"  # noqa: SLF001
            assert answerer.connectionState == "connected"
            assert manager.active_session_ids == [session_id]
            assert double.deletions == 0
            assert _diagnostic_lines(caplog, "webrtc.turn.allocate") == [
                f"webrtc.turn.allocate transport=udp port={port}"
            ]
            # One line per peer: the offerer and the answerer.
            assert (
                _diagnostic_lines(caplog, "webrtc.ice.selected")
                == ["webrtc.ice.selected local=host remote=host"] * 2
            )
    finally:
        await manager.close_all()
        await offerer.close()
        if double.transport is not None:
            double.transport.close()


@pytest.mark.timeout(15)
async def test_relay_only_bind_refusal_leaves_dial_to_its_deadline(
    virtual_clock: VirtualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_ice_gathering_policy()
    caplog.set_level("INFO", logger=_ICE_LOGGER)
    double = await _double_with([401])
    double.drop_nonce_on_error = {1}
    connection = _relay_only_connection(double)
    failures: list[TurnFailureReason] = []
    started = asyncio.Event()

    async def dial() -> None:
        async with asyncio.timeout(1):
            started.set()
            await connection.connect()

    try:
        with apply_ice_gathering_policy(on_turn_failure=failures.append):
            await connection.gather_candidates()
        assert [candidate.type for candidate in connection.local_candidates] == [
            "relay"
        ]
        connection.remote_username = "remote"
        connection.remote_password = "password"
        await connection.add_remote_candidate(_remote_candidate())
        task = asyncio.create_task(dial())
        try:
            await started.wait()
            refusal = await await_until(
                lambda: _diagnostic_lines(caplog, "webrtc.turn.peer_refused")
            )
            assert not connection._nominated  # noqa: SLF001
            assert not task.done()
            assert failures == []
            assert refusal == [
                "webrtc.turn.peer_refused method=CHANNEL_BIND error_code=401"
            ]
            await virtual_clock.elapse(1)
            with pytest.raises(TimeoutError):
                await task
            assert _diagnostic_lines(caplog, "webrtc.ice.selected") == []
            assert double.deletions == 0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    finally:
        await connection.close()
        if double.transport is not None:
            double.transport.close()


@pytest.mark.timeout(15)
@pytest.mark.parametrize(
    "url", ["turns:127.0.0.1:3478", "turn:127.0.0.1:3478?transport=tcp"]
)
async def test_stalled_turn_stream_aborts_at_recovery_deadline(
    url: str, virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    aiortc = pytest.importorskip("aiortc")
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
        assert manager.active_session_ids == [answer["sessionId"]]
        assert events == []
        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S)
        assert stream.abort_calls == 1
        assert events == []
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
    caplog.set_level("INFO", logger=_ICE_LOGGER)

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
        answerer = manager._sessions[answer["sessionId"]].pc  # noqa: SLF001
        connection = answerer.sctp.transport.transport._connection  # noqa: SLF001
        (local,) = connection.local_candidates
        remote = _remote_candidate()
        # The double handles TURN control traffic. Select the pair using
        # aioice's non-ICE peer API so it can carry data through the relay.
        await connection.add_remote_candidate(remote)
        connection.set_selected_pair(1, local.foundation, remote.foundation)
        if refresh:
            # The first data over the pair binds a TURN channel: a request on
            # a real socket with TURN_RECOVERY_TIMEOUT_S (2 virtual s) to be
            # answered. Bind it with the clock still, or elapse(500) can spend
            # those seconds before the reply is read.
            await connection.send(b"bind the channel")
            await await_until(
                lambda: send_tasks and all(task.done() for task in send_tasks),
                description="the TURN channel bound",
            )
            assert clients[0].peer_to_channel, "no TURN channel bound"
        double.move_pop(code, refresh=refresh)
        if refresh:
            await virtual_clock.elapse(500)
        else:
            await connection.send(b"through the selected relay")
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
        method = "REFRESH" if refresh else "CHANNEL_BIND"
        assert [record.getMessage() for record in records] == [
            f"webrtc.turn.allocate transport=udp port={port}",
            *(["webrtc.turn.nonce_retry"] if code != 437 else []),
            f"webrtc.turn.allocation_lost method={method} error_code={code}",
            "webrtc.turn.allocation_delete",
        ]
    finally:
        await manager.close_all()
        await offerer.close()
        double.transport.close()


async def test_channel_bind_403_is_not_retried(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A forbidden peer: no refresh, no second bind, the allocation stays."""
    install_ice_gathering_policy()
    double = await _double_with([403])
    async with _allocated(double) as client:
        async with asyncio.timeout(_OP_TIMEOUT_S):
            await client.send_data(b"refused", _PEER)
            await client.send_data(b"later", _PEER)
        assert double.deletions == 0
    assert len(double.binds()) == 1
    assert _diagnostic_lines(caplog, "webrtc.turn.peer_refused") == [
        "webrtc.turn.peer_refused method=CHANNEL_BIND error_code=403"
    ]


async def test_channel_bind_437_loses_the_allocation_for_any_peer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Allocation Mismatch is about the allocation, not about the peer bound."""
    install_ice_gathering_policy()
    double = await _double_with([437])
    async with _allocated(double) as client:
        with pytest.raises(TurnAllocationError, match=TURN_ALLOCATION_LOST):
            async with asyncio.timeout(_OP_TIMEOUT_S):
                await client.channel_bind(0x4000, _PEER)
        await await_until(lambda: double.deletions == 1)
    assert _diagnostic_lines(caplog, "webrtc.turn.allocation_lost") == [
        "webrtc.turn.allocation_lost method=CHANNEL_BIND error_code=437"
    ]


@pytest.mark.parametrize(
    "errors",
    [[401], [401, 401], [438, 438]],
    ids=["bare-401", "repeated-401", "repeated-438"],
)
async def test_channel_bind_refusal_drops_queued_and_later_sends(
    caplog: pytest.LogCaptureFixture, errors: list[int]
) -> None:
    install_ice_gathering_policy()
    double = await _double_with(list(errors))
    if len(errors) == 1:
        double.drop_nonce_on_error = {1}
    bind_response = asyncio.get_running_loop().create_future()
    double.held_bind_response = bind_response
    failures: list[TurnFailureReason] = []
    with apply_ice_gathering_policy(on_turn_failure=failures.append):
        async with _allocated(double) as client:
            async with asyncio.timeout(_OP_TIMEOUT_S), asyncio.TaskGroup() as group:
                binding = group.create_task(client.send_data(b"binding", _PEER))
                packet, addr = await bind_response
                cancelled = group.create_task(client.send_data(b"cancelled", _PEER))
                await await_until(lambda: client.peer_connect_waiters.get(_PEER))
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
                queued = group.create_task(client.send_data(b"queued", _PEER))
                await await_until(lambda: len(client.peer_connect_waiters[_PEER]) == 2)
                assert double.transport is not None
                double.held_bind_response = None
                double.transport.sendto(packet, addr)
            assert binding.result() is None
            assert queued.result() is None
            await client.send_data(b"later", _PEER)
            assert _PEER not in client.peer_connect_waiters
            assert double.bound_peers == [_PEER] * len(errors)
            assert double.channel_data == []
            assert double.deletions == 0
    assert failures == []
    assert _diagnostic_lines(caplog, "webrtc.turn.peer_refused") == [
        f"webrtc.turn.peer_refused method=CHANNEL_BIND error_code={errors[0]}"
    ]


@pytest.mark.timeout(15)
@pytest.mark.parametrize(
    "unreadable", [False, True], ids=["selected", "unreadable-pair"]
)
async def test_relay_loss_without_gather_policy(
    unreadable: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    install_ice_gathering_policy()
    double = await _double_with([401])
    double.drop_nonce_on_error = {1}
    connection = _relay_only_connection(double)
    failures: list[TurnFailureReason] = []
    try:
        # Exercise the original component gather path with a failure
        # handler installed, but without a gathering policy.
        token = ice_gathering._turn_failure_handler.set(failures.append)  # noqa: SLF001
        try:
            await connection.gather_candidates()
        finally:
            ice_gathering._turn_failure_handler.reset(token)  # noqa: SLF001
        (local,) = connection.local_candidates
        remote = _remote_candidate()
        await connection.add_remote_candidate(remote)
        connection.set_selected_pair(1, local.foundation, remote.foundation)
        if unreadable:
            pair = connection._nominated[1]  # noqa: SLF001
            monkeypatch.delattr(pair.protocol, "local_candidate")
        await connection.send(b"through the selected relay")
        await await_until(lambda: double.deletions == 1)
        assert _diagnostic_lines(caplog, "webrtc.turn.allocation_lost") == [
            "webrtc.turn.allocation_lost method=CHANNEL_BIND error_code=401"
        ]
        assert failures == ([] if unreadable else [TURN_ALLOCATION_LOST])
    finally:
        await connection.close()
        if double.transport is not None:
            double.transport.close()


async def _elapse_to_the_loss(
    virtual_clock: VirtualClock, failures: list[TurnFailureReason]
) -> None:
    """Stop the clock at the loss: the deletion that follows crosses a real socket.

    A clock that ran on would repeat the deletion before its answer is read.
    """
    await virtual_clock.elapse_until(
        lambda: failures, limit=_TRANSACTION_S, description="the relay loss"
    )


@pytest.mark.timeout(15)
@pytest.mark.parametrize("silent", [False, True], ids=["refused", "silent"])
async def test_bind_refusal_closes_relay_only_for_its_nominated_peer(
    virtual_clock: VirtualClock,
    caplog: pytest.LogCaptureFixture,
    silent: bool,
) -> None:
    install_ice_gathering_policy()
    double = await _double_with([])
    double.drop_nonce_on_error = {1, 2}
    connection = _relay_only_connection(double)
    failures: list[TurnFailureReason] = []
    try:
        with apply_ice_gathering_policy(on_turn_failure=failures.append):
            await connection.gather_candidates()
        (local,) = connection.local_candidates
        remote = _remote_candidate()
        await connection.add_remote_candidate(remote)
        connection.set_selected_pair(1, local.foundation, remote.foundation)
        pair = connection._nominated[1]  # noqa: SLF001
        client = pair.protocol.transport._TurnTransport__inner_protocol  # noqa: SLF001

        await connection.send(b"first payload")
        await await_until(lambda: double.channel_data == [b"first payload"])
        double._bind_errors.append(401)  # noqa: SLF001

        other_peer = (_PEER[0], _PEER[1] + 1)
        await client.send_data(b"other peer", other_peer)
        await client.send_data(b"other peer again", other_peer)
        assert double.bound_peers == [_PEER, other_peer]
        assert double.deletions == 0
        assert failures == []

        if silent:
            double.drop_binds = True
        else:
            double._bind_errors.append(401)  # noqa: SLF001
        client.channel_refresh_at[client.peer_to_channel[_PEER]] = 0
        await connection.send(b"nominated peer")
        if silent:
            await await_until(lambda: double.bound_peers == [_PEER, other_peer, _PEER])
            # The old binding is still valid: silence is no loss yet (MOR-7092).
            await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S + 1)
            assert failures == []
            await _elapse_to_the_loss(virtual_clock, failures)
        await await_until(client.transport.is_closing)
        # The deletion datagram can still be on its way when the socket closes.
        await await_until(lambda: double.deletions == 1)
        assert double.bound_peers[:3] == [_PEER, other_peer, _PEER]
        if silent:
            assert all(peer == _PEER for peer in double.bound_peers[3:])
        else:
            assert len(double.bound_peers) == 3
        assert _diagnostic_lines(caplog, "webrtc.turn.peer_refused") == [
            "webrtc.turn.peer_refused method=CHANNEL_BIND error_code=401"
        ]
        error_code = None if silent else 401
        assert _diagnostic_lines(caplog, "webrtc.turn.allocation_lost") == [
            f"webrtc.turn.allocation_lost method=CHANNEL_BIND error_code={error_code}"
        ]
    finally:
        await connection.close()
        if double.transport is not None:
            double.transport.close()
    assert double.deletions == 1
    assert failures == [TURN_ALLOCATION_LOST]


async def test_teardown_closes_both_endpoint_transports() -> None:
    """MOR-4704: leaving the block closes the client's and the responder's
    transports instead of leaving them to garbage collection."""
    double = await _double_with([])
    async with _allocated(double) as client:
        client_transport = client.transport
    assert double.transport is not None
    assert double.transport.is_closing()
    assert client_transport.is_closing()


@pytest.mark.timeout(15)
async def test_silent_refresh_reports_the_selected_relay_lost_once(
    virtual_clock: VirtualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """core#5372: an unanswered Refresh ends the link before the grant ends."""
    install_ice_gathering_policy()
    double = await _double_with([])
    connection = _relay_only_connection(double)
    failures: list[TurnFailureReason] = []
    try:
        with apply_ice_gathering_policy(on_turn_failure=failures.append):
            await connection.gather_candidates()
        (local,) = connection.local_candidates
        remote = _remote_candidate()
        await connection.add_remote_candidate(remote)
        connection.set_selected_pair(1, local.foundation, remote.foundation)
        double.drop_refreshes = True

        await virtual_clock.elapse(500)
        await await_until(
            lambda: any(name == "REFRESH" for name, *_ in double.requests)
        )
        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S + 1)
        assert failures == []
        await _elapse_to_the_loss(virtual_clock, failures)
        await await_until(lambda: double.deletions == 1)
        assert failures == [TURN_ALLOCATION_LOST]
        assert _diagnostic_lines(caplog, "webrtc.turn.allocation_lost") == [
            "webrtc.turn.allocation_lost method=REFRESH error_code=None"
        ]
    finally:
        await connection.close()
        if double.transport is not None:
            double.transport.close()


@contextlib.asynccontextmanager
async def _selected_relay(
    double: _TurnDouble, failures: list[TurnFailureReason]
) -> AsyncIterator[tuple[Any, Any]]:
    """A connection whose selected pair runs over ``double``, and its TURN client."""
    install_ice_gathering_policy()
    connection = _relay_only_connection(double)
    try:
        with apply_ice_gathering_policy(on_turn_failure=failures.append):
            await connection.gather_candidates()
        (local,) = connection.local_candidates
        remote = _remote_candidate()
        await connection.add_remote_candidate(remote)
        connection.set_selected_pair(1, local.foundation, remote.foundation)
        pair = connection._nominated[1]  # noqa: SLF001
        yield connection, pair.protocol.transport._TurnTransport__inner_protocol  # noqa: SLF001
    finally:
        await connection.close()
        if double.transport is not None:
            double.transport.close()


@pytest.mark.timeout(15)
async def test_late_channel_renewal_keeps_the_session_and_its_data_flowing(
    virtual_clock: VirtualClock,
) -> None:
    """MOR-7092: an answer after 3 s ended a session whose binding was valid."""
    double = await _double_with([])
    failures: list[TurnFailureReason] = []
    async with _selected_relay(double, failures) as (connection, client):
        await connection.send(b"first")
        await await_until(lambda: double.channel_data == [b"first"])

        held = asyncio.get_running_loop().create_future()
        double.held_bind_response = held
        client.channel_refresh_at[client.peer_to_channel[_PEER]] = 0
        # No send waits for the renewal, and only one of them starts it.
        await connection.send(b"second")
        await connection.send(b"third")
        await await_until(
            lambda: double.channel_data == [b"first", b"second", b"third"]
        )
        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S + 1)
        await await_until(held.done)
        assert len(client.transactions) == 1
        assert double.transport is not None
        double.transport.sendto(*held.result())
        await await_until(lambda: not client.transactions)

        # The first bind, and the renewal sent at 0, 0.5 and 1.5 s.
        await await_until(lambda: len(double.binds()) == 4)
        await virtual_clock.elapse(_TRANSACTION_S)
        await connection.send(b"fourth")
        await await_until(lambda: double.channel_data[-1] == b"fourth")
        assert len(double.binds()) == 4
        assert failures == []
        assert double.deletions == 0


@pytest.mark.timeout(15)
async def test_late_allocation_renewal_keeps_the_session(
    virtual_clock: VirtualClock,
) -> None:
    double = await _double_with([])
    failures: list[TurnFailureReason] = []
    async with _selected_relay(double, failures) as (_, client):
        double.drop_refreshes = True
        await virtual_clock.elapse(500)
        await await_until(
            lambda: any(name == "REFRESH" for name, *_ in double.requests)
        )
        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S + 1)
        double.drop_refreshes = False
        await virtual_clock.elapse(1)
        # The answer crosses a real socket: the clock must not pass it by.
        await await_until(lambda: double.refreshes and not client.transactions)
        await virtual_clock.elapse(_TRANSACTION_S)
        assert failures == []
        assert double.deletions == 0


@pytest.mark.timeout(15)
async def test_closing_during_a_channel_renewal_releases_the_allocation(
    virtual_clock: VirtualClock,
) -> None:
    double = await _double_with([])
    failures: list[TurnFailureReason] = []
    tasks_before = asyncio.all_tasks()
    async with _selected_relay(double, failures) as (connection, client):
        await connection.send(b"first")
        await await_until(lambda: double.channel_data == [b"first"])
        double.drop_binds = True
        client.channel_refresh_at[client.peer_to_channel[_PEER]] = 0
        await connection.send(b"second")
        await await_until(lambda: len(double.binds()) == 2)
        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S + 1)
    await await_until(
        lambda: not (asyncio.all_tasks() - tasks_before),
        description="the renewal and the deletion finished",
    )
    assert double.deletions == 1
    assert failures == []
    assert not client.transactions


@pytest.mark.timeout(15)
async def test_an_expired_channel_is_bound_again_before_anything_is_sent(
    virtual_clock: VirtualClock,
) -> None:
    """Without a valid binding the relay would drop the data."""
    double = await _double_with([])
    failures: list[TurnFailureReason] = []
    async with _selected_relay(double, failures) as (connection, client):
        await connection.send(b"first")
        await await_until(lambda: double.channel_data == [b"first"])
        # The allocation is renewed on the way; let its answer arrive.
        await virtual_clock.elapse(500)
        await await_until(lambda: double.refreshes == 1 and not client.transactions)
        await virtual_clock.elapse(ice_gathering.TURN_CHANNEL_LIFETIME_S - 500)
        double.drop_binds = True
        client.channel_refresh_at[client.peer_to_channel[_PEER]] = 0
        await connection.send(b"second")
        await await_until(lambda: len(double.binds()) == 2)
        assert double.channel_data == [b"first"]
        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S)
        await await_until(lambda: failures == [TURN_ALLOCATION_LOST])


@pytest.mark.timeout(15)
async def test_a_new_peer_is_bound_while_a_renewal_waits(
    virtual_clock: VirtualClock,
) -> None:
    double = await _double_with([])
    failures: list[TurnFailureReason] = []
    async with _selected_relay(double, failures) as (_, client):
        double.drop_refreshes = True
        await virtual_clock.elapse(500)
        await await_until(
            lambda: any(name == "REFRESH" for name, *_ in double.requests)
        )
        # No clock time passes: the silent Refresh holds nothing up.
        await client.send_data(b"new peer", (_PEER[0], _PEER[1] + 1))
        await await_until(lambda: double.channel_data == [b"new peer"])
        assert failures == []


@pytest.mark.timeout(15)
async def test_an_unanswered_renewal_for_an_unused_peer_is_asked_again(
    virtual_clock: VirtualClock,
) -> None:
    """ICE may check a peer again later; its binding must not run out unseen."""
    double = await _double_with([])
    failures: list[TurnFailureReason] = []
    unused_peer = (_PEER[0], _PEER[1] + 1)
    async with _selected_relay(double, failures) as (_, client):
        await client.send_data(b"bound", unused_peer)
        double.drop_binds = True
        client.channel_refresh_at[client.peer_to_channel[unused_peer]] = 0
        await client.send_data(b"renewing", unused_peer)
        await await_until(lambda: len(double.binds()) == 2)
        await virtual_clock.elapse(TURN_RECOVERY_TIMEOUT_S)
        await await_until(lambda: not client.transactions)
        # The first bind, and the renewal sent at 0, 0.5 and 1.5 s.
        await await_until(lambda: len(double.binds()) == 4)

        double.drop_binds = False
        await client.send_data(b"again", unused_peer)
        await await_until(lambda: len(double.binds()) == 5)
        assert failures == []


@pytest.mark.timeout(15)
async def test_two_renewals_refused_together_report_one_loss(
    virtual_clock: VirtualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    double = await _double_with([])
    failures: list[TurnFailureReason] = []
    async with _selected_relay(double, failures) as (connection, client):
        await connection.send(b"first")
        await await_until(lambda: double.channel_data == [b"first"])
        refuse = asyncio.Event()

        async def refused(request: Any) -> Any:
            await refuse.wait()
            raise aioice_stun.TransactionFailed(
                _error(request.message_method, b"0" * 12, 437, "Mismatch", None)
            )

        request = client.request
        client.request = refused
        try:
            await virtual_clock.elapse(500)
            client.channel_refresh_at[client.peer_to_channel[_PEER]] = 0
            await connection.send(b"second")
            await await_until(lambda: double.channel_data[-1] == b"second")
            refuse.set()
            await await_until(lambda: failures)
        finally:
            client.request = request
        await await_until(client.transport.is_closing)
    assert failures == [TURN_ALLOCATION_LOST]
    assert len(_diagnostic_lines(caplog, "webrtc.turn.allocation_lost")) == 1

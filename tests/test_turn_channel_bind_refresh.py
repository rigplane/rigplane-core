"""ChannelBind 401/438: one nonce refresh inside the same attempt (MOR-4677).

Field evidence (Sentry RIGPLANE-PRO-C, phone-hotspot session 2026-11-22):
after a successful Allocate, Cloudflare TURN rejected ChannelBind with 401;
aioice's single retry (same credentials, rotated nonce) was rejected again
and ``TransactionFailed: STUN transaction failed (401)`` escaped
``request_with_retry``, failing the whole first connect attempt. A fresh
grant on the next attempt connected.

These tests drive the real aioice ``TurnClient`` (UDP) against a
small in-test STUN/TURN responder on loopback: no real network, no real
TURN server. The responder speaks just enough STUN framing (via aioice's
own ``stun`` codec) to Allocate and ChannelBind, with a scripted
401/438-then-accept sequence per test.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from rigplane.testing.timing import VirtualClock, await_until

aioice_stun: Any = pytest.importorskip("aioice.stun", reason="aioice not installed")
aioice_turn: Any = pytest.importorskip("aioice.turn", reason="aioice not installed")

from rigplane.web.transport.ice_gathering import (  # noqa: E402
    MAX_TURN_REALLOCATIONS,
    TURN_ALLOCATION_LOST,
    TURN_CREDENTIALS_EXPIRED,
    TURN_REALLOCATION_TIMEOUT_S,
    TURN_RELAY_ADDRESS_CHANGED,
    IceServer,
    TurnAllocationError,
    apply_ice_gathering_policy,
    install_ice_gathering_policy,
)

_REALM = "test-realm"
_PEER: tuple[str, int] = ("192.0.2.1", 9999)  # TEST-NET-1: bound, never contacted
_OP_TIMEOUT_S = 10.0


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
    """Scripted STUN/TURN responder: Allocate 401-once-then-accept, and a
    per-test ChannelBind error script (each entry one 401/438/403 with a
    fresh nonce, then accept). Every request is recorded as
    ``(method, username?, integrity?, nonce?)`` and every served bind-error
    nonce is kept, so tests assert the exact packet-level trace.
    """

    def __init__(self, bind_errors: list[int]) -> None:
        self._bind_errors = list(bind_errors)
        self._nonce_seq = 0
        self._allocated = False
        self._bind_error_no = 0
        self.allocations = 0
        self.refreshes = 0
        self.deletions = 0
        self.refresh_errors: list[int] = []
        self.reject_credentials = False
        self.drop_binds = False
        self.drop_rebind = False
        self.peer_password: str | None = None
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
            if self.peer_password is not None:
                request = aioice_stun.parse_message(data[4:])
                assert "USE-CANDIDATE" not in request.attributes
                response = aioice_stun.Message(
                    message_method=aioice_stun.Method.BINDING,
                    message_class=aioice_stun.Class.RESPONSE,
                    transaction_id=request.transaction_id,
                    attributes={"XOR-MAPPED-ADDRESS": ("127.0.0.1", self.relay_port)},
                )
                response.add_message_integrity(self.peer_password.encode())
                payload = bytes(response)
                assert self.transport is not None
                self.transport.sendto(
                    data[:2] + len(payload).to_bytes(2, "big") + payload, addr
                )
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
            if "USERNAME" not in attrs or self.reject_credentials:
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
            if self.drop_binds or (self.drop_rebind and self.allocations > 1):
                return
            if self._bind_errors:
                self._bind_error_no += 1
                code = self._bind_errors.pop(0)
                reason = "Stale Nonce" if code == 438 else "Unauthorized"
                nonce = (
                    None
                    if self._bind_error_no in self.drop_nonce_on_error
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
                "Auth",
                _fresh_nonce(self),
            )
        else:
            lifetime = attrs["LIFETIME"]
            if lifetime:
                self.refreshes += 1
            else:
                self._allocated = False
                self.deletions += 1
            response = aioice_stun.Message(
                message_method=request.message_method,
                message_class=aioice_stun.Class.RESPONSE,
                transaction_id=request.transaction_id,
                attributes={"LIFETIME": lifetime},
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

    def move_pop(self, *, refresh: bool = False) -> None:
        self._allocated = False
        errors = self.refresh_errors if refresh else self._bind_errors
        errors.extend([401, 438, 401, 438])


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


async def test_channel_bind_single_401_recovered_by_aioice_itself() -> None:
    """Baseline: one 401 on ChannelBind is absorbed by aioice's own retry.

    Pins the behaviour the MOR-4677 fix builds on: the retry carries the
    fresh nonce from the 401 plus MESSAGE-INTEGRITY, and the bind succeeds.
    """
    double = await _double_with([401])
    async with _allocated(double) as client:
        async with asyncio.timeout(_OP_TIMEOUT_S):
            await client.channel_bind(0x4000, _PEER)
    binds = double.binds()
    assert len(binds) == 2
    assert all(username and integrity for _, username, integrity, _ in binds)
    assert binds[1][3] == double.bind_nonces[0]


async def test_channel_bind_double_401_recovered_with_one_nonce_refresh() -> None:
    """MOR-4677: a second consecutive 401 (fresh nonce) is recovered inside
    the SAME attempt by refreshing the nonce once more and rebinding."""
    install_ice_gathering_policy()
    double = await _double_with([401, 401])
    async with _allocated(double) as client:
        async with asyncio.timeout(_OP_TIMEOUT_S):
            await client.channel_bind(0x4000, _PEER)
    binds = double.binds()
    assert len(binds) == 3
    assert all(username and integrity for _, username, integrity, _ in binds)
    # The third bind carries the nonce from the SECOND 401, not the first.
    assert binds[1][3] == double.bind_nonces[0]
    assert binds[2][3] == double.bind_nonces[1]
    assert double.bind_nonces[0] != double.bind_nonces[1]


class _RelayReceiver(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.errors: list[Exception] = []
        self.closed = asyncio.Event()

    def error_received(self, exc: Exception) -> None:
        self.errors.append(exc)

    def connection_lost(self, exc: Exception | None) -> None:
        self.closed.set()


@contextlib.asynccontextmanager
async def _relay_endpoint() -> AsyncIterator[tuple[_TurnDouble, Any, _RelayReceiver]]:
    install_ice_gathering_policy()
    double = await _double_with([])
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    old_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: unhandled.append(context))
    assert double.transport is not None
    try:
        async with asyncio.timeout(_OP_TIMEOUT_S):
            transport, protocol = await aioice_turn.create_turn_endpoint(
                _RelayReceiver,
                double.transport.get_extra_info("sockname"),
                "user",
                "pw",
            )
        try:
            yield double, transport, protocol
        finally:
            transport.close()
            await await_until(
                protocol.closed.is_set, description="TURN transport close"
            )
    finally:
        double.transport.close()
        loop.set_exception_handler(old_handler)
        assert unhandled == []


async def test_channel_bind_reallocates_after_pop_move() -> None:
    async with _relay_endpoint() as (double, transport, protocol):
        client = transport._TurnTransport__inner_protocol
        initial_refresh = client.refresh_task
        double.move_pop()
        transport.sendto(b"first packet", _PEER)
        await await_until(lambda: double.channel_data, description="relayed packet")
        assert double.allocations == 2
        assert len(double.binds()) == 5
        assert double.channel_data == [b"first packet"]
        assert protocol.errors == []
        refresh = client.refresh_task
        assert refresh is not initial_refresh
        transport.close()
        await await_until(protocol.closed.is_set)
        assert initial_refresh.cancelled()
        assert refresh.cancelled()
        assert double.deletions == 1


@pytest.mark.timeout(15)
async def test_turn_close_does_not_repeat_an_allocation_deletion() -> None:
    async with _relay_endpoint() as (double, transport, protocol):
        client = transport._TurnTransport__inner_protocol
        request = aioice_stun.Message(
            message_method=aioice_stun.Method.REFRESH,
            message_class=aioice_stun.Class.REQUEST,
            attributes={"LIFETIME": 0},
        )
        async with asyncio.timeout(_OP_TIMEOUT_S):
            await client.request_with_retry(request)
        assert double.deletions == 1

        transport.close()
        await await_until(protocol.closed.is_set)
        assert double.deletions == 1


async def test_channel_bind_stops_after_reallocation_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with _relay_endpoint() as (double, transport, protocol):
        for i in range(MAX_TURN_REALLOCATIONS):
            double.move_pop()
            transport.sendto(b"packet", ("192.0.2.1", _PEER[1] + i))
            await await_until(lambda: len(double.channel_data) == i + 1)
        double.move_pop()
        transport.sendto(b"packet", ("192.0.2.1", _PEER[1] + MAX_TURN_REALLOCATIONS))
        await await_until(lambda: protocol.errors, description="closed TURN reason")
        assert len(protocol.errors) == 1
        assert isinstance(protocol.errors[0], TurnAllocationError)
        assert protocol.errors[0].reason == TURN_ALLOCATION_LOST
        assert double.allocations == 1 + MAX_TURN_REALLOCATIONS
        assert len(double.binds()) == 5 * MAX_TURN_REALLOCATIONS + 4
        assert [
            r.reason
            for r in caplog.records
            if r.msg.startswith("webrtc.turn.allocation_failed")
        ] == [TURN_ALLOCATION_LOST]


@pytest.mark.parametrize(
    ("expired", "reason"),
    [(True, TURN_CREDENTIALS_EXPIRED), (False, TURN_RELAY_ADDRESS_CHANGED)],
)
async def test_turn_retires_ice_candidate_when_allocate_cannot_restore_it(
    expired: bool, reason: str
) -> None:
    aioice_ice = pytest.importorskip("aioice.ice")
    install_ice_gathering_policy()
    double = await _double_with([])
    assert double.transport is not None
    connection = aioice_ice.Connection(ice_controlling=True)
    protocol = None
    with apply_ice_gathering_policy() as session:
        try:
            _, protocol = await aioice_ice.relayed_candidate(
                component=1,
                hide_related_address=False,
                protocol_factory=lambda: aioice_ice.StunProtocol(connection),
                turn_server=double.transport.get_extra_info("sockname"),
                turn_username="user",
                turn_password="pw",
                turn_ssl=False,
                turn_transport="udp",
            )
            double.move_pop()
            double.reject_credentials = expired
            double.relay_port += 1
            request = aioice_stun.Message(
                aioice_stun.Method.BINDING, aioice_stun.Class.REQUEST
            )
            with pytest.raises(aioice_stun.TransactionError):
                async with asyncio.timeout(_OP_TIMEOUT_S):
                    await protocol.request(request, _PEER)
            assert session.failure == reason
            assert session.reallocations == 1
            assert double.allocations == (1 if expired else 2)
            assert double.deletions == (0 if expired else 1)
            assert double.channel_data == []
        finally:
            if protocol is not None:
                await protocol.close()
            await connection.close()
            double.transport.close()


@pytest.mark.timeout(15)
@pytest.mark.parametrize("close_while_binding", [False, True])
async def test_silent_channel_bind_queue_has_one_deadline(
    virtual_clock: VirtualClock,
    close_while_binding: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _relay_endpoint() as (double, transport, protocol):
        client = transport._TurnTransport__inner_protocol
        refresh = client.refresh_task
        transport.sendto(b"first packet", _PEER)
        await await_until(lambda: double.channel_data == [b"first packet"])
        send_data = client.send_data
        sends: list[asyncio.Task[Any]] = []

        async def observe_send(data: bytes, addr: tuple[str, int]) -> None:
            task = asyncio.current_task()
            assert task is not None
            sends.append(task)
            await send_data(data, addr)

        monkeypatch.setattr(client, "send_data", observe_send)
        client.channel_refresh_at[client.peer_to_channel[_PEER]] = 0
        double.drop_binds = True
        transport.sendto(b"expired channel", _PEER)
        for offset in (1, 2, 2, 3):
            transport.sendto(b"queued packet", (_PEER[0], _PEER[1] + offset))
        await await_until(lambda: len(double.binds()) == 2 and len(sends) == 5)
        if close_while_binding:
            # No virtual time passes. Deletion has to bypass the lost bind.
            transport.close()
        else:
            await virtual_clock.elapse(TURN_REALLOCATION_TIMEOUT_S)
        await await_until(protocol.closed.is_set)
        await await_until(lambda: all(send.done() for send in sends))
        assert not client.transactions
        assert refresh.cancelled()
        assert double.channel_data == [b"first packet"]
        assert set(double.bound_peers) == {_PEER}
        if close_while_binding:
            assert all(send.cancelled() for send in sends)
            assert len(double.binds()) == 2
            assert double.deletions == 1
            assert protocol.errors == []
        else:
            assert double.allocations == 1
            assert {error.reason for error in protocol.errors} == {TURN_ALLOCATION_LOST}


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
async def test_failed_rebind_releases_replacement_allocation(
    virtual_clock: VirtualClock,
) -> None:
    async with _relay_endpoint() as (double, transport, protocol):
        double.move_pop()
        double.drop_rebind = True
        transport.sendto(b"packet", _PEER)
        await await_until(lambda: double.allocations == 2 and len(double.binds()) == 5)
        await virtual_clock.elapse(TURN_REALLOCATION_TIMEOUT_S)
        await await_until(lambda: double.deletions == 1 and protocol.closed.is_set())
        assert [error.reason for error in protocol.errors] == [TURN_ALLOCATION_LOST]
        assert double.channel_data == []


@pytest.mark.timeout(15)
async def test_retired_succeeded_relay_check_ends_correlated_session(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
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
    offerer = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
    try:
        offerer.createDataChannel("control")
        offer = await offerer.createOffer()
        double.peer_password = (
            offerer.sctp.transport.transport.iceGatherer.getLocalParameters().password
        )
        sdp = offer.sdp.replace(
            "a=mid:0\r\n",
            "a=mid:0\r\n"
            f"a=candidate:remote 1 udp 2130706431 {_PEER[0]} {_PEER[1]} typ host\r\n"
            "a=end-of-candidates\r\n",
        )
        port = double.transport.get_extra_info("sockname")[1]
        ice = [
            IceServer(urls=[f"turn:127.0.0.1:{port}"], username="user", credential="pw")
        ]
        answer = await manager.negotiate(sdp, "offer", ice, correlation_id="retired")
        session = manager._sessions[answer["sessionId"]]
        connection = session.pc.sctp.transport.transport._connection
        await await_until(
            lambda: (
                connection._check_list
                and connection._check_list[0].state
                == aioice_ice.CandidatePair.State.SUCCEEDED
            )
        )
        assert connection._remote_candidates_end
        assert not connection._nominated
        assert events == []
        pair = connection._check_list[0]
        assert pair.local_candidate.port == double.relay_port
        double.move_pop(refresh=True)
        double.relay_port += 1
        await virtual_clock.elapse(500)
        await await_until(lambda: events, description="terminal event after relay loss")
        assert pair.state == aioice_ice.CandidatePair.State.FAILED
        assert double.deletions == 1
        assert manager.active_session_ids == []
        assert [
            (name, data["correlation_id"], data["reason"]) for name, data in events
        ] == [("webrtc_session_ended", "retired", TURN_RELAY_ADDRESS_CHANGED)]
        replacement = await manager.negotiate(sdp, "offer", ice)
        assert replacement["sessionId"] != answer["sessionId"]
        assert any(
            f" {double.relay_port} typ relay" in line
            for line in replacement["sdp"].splitlines()
        )
    finally:
        await manager.close_all()
        await offerer.close()
        double.transport.close()


@pytest.mark.timeout(15)
async def test_allocation_refresh_reallocates_after_pop_move(
    virtual_clock: VirtualClock,
) -> None:
    install_ice_gathering_policy()
    double = await _double_with([])
    async with _allocated(double) as client:
        double.move_pop(refresh=True)
        await virtual_clock.elapse(500)
        await await_until(
            lambda: double.allocations == 2, description="replacement allocation"
        )
        await await_until(
            lambda: not client.transactions, description="Allocate completion"
        )
        assert len([r for r in double.requests if r[0] == "REFRESH"]) == 4
        assert not client.refresh_task.done()
        await virtual_clock.elapse(500)
        await await_until(
            lambda: double.refreshes == 1, description="refresh after reallocation"
        )


async def test_channel_bind_double_438_recovered_with_one_nonce_refresh() -> None:
    """MOR-4677, 438 variant: two consecutive stale-nonce answers are
    recovered inside the same attempt the same way."""
    install_ice_gathering_policy()
    double = await _double_with([438, 438])
    async with _allocated(double) as client:
        async with asyncio.timeout(_OP_TIMEOUT_S):
            await client.channel_bind(0x4000, _PEER)
    binds = double.binds()
    assert len(binds) == 3
    assert binds[2][3] == double.bind_nonces[1]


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
    """A 401 that carries no fresh NONCE cannot be refreshed: it surfaces
    instead of rebinding with a stale nonce."""
    install_ice_gathering_policy()
    double = await _double_with([401, 401])
    double.drop_nonce_on_error = {2}
    async with _allocated(double) as client:
        with pytest.raises(aioice_stun.TransactionFailed):
            async with asyncio.timeout(_OP_TIMEOUT_S):
                await client.channel_bind(0x4000, _PEER)
    assert len(double.binds()) == 2


async def test_teardown_closes_both_endpoint_transports() -> None:
    """MOR-4704: leaving the block closes the client's and the responder's
    transports instead of leaving them to garbage collection."""
    double = await _double_with([])
    async with _allocated(double) as client:
        client_transport = client.transport
    assert double.transport is not None
    assert double.transport.is_closing()
    assert client_transport.is_closing()

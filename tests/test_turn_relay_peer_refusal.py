"""A TURN refusal for one ICE peer address must leave the relay usable."""

from __future__ import annotations

import asyncio
import gc
import struct
from collections import Counter
from contextlib import AsyncExitStack
from typing import Any

import pytest

from rigplane.testing.timing import VirtualClock

ice = pytest.importorskip("aioice.ice", reason="needs the [webrtc] extra")
stun = pytest.importorskip("aioice.stun")
turn = pytest.importorskip("aioice.turn")

from rigplane.web.transport.ice_gathering import (  # noqa: E402
    apply_ice_gathering_policy,
    install_ice_gathering_policy,
)

_Address = tuple[str, int]
_LOOPBACK = ("127.0.0.1", 0)
_PRIVATE_PEER = ("10.0.0.7", 5000)
_REALM = "test-realm"
_NONCE = b"test-nonce"
_NEXT_NONCE = b"next-nonce"
_KEY = turn.make_integrity_key("user", _REALM, "pw")


class _RelaySocket(asyncio.DatagramProtocol):
    def __init__(self, server: _TurnResponder) -> None:
        self.server = server
        self.transport: asyncio.DatagramTransport
        self.client: _Address | None = None
        self.channels: dict[int, _Address] = {}

    def datagram_received(self, data: bytes, addr: _Address) -> None:
        for channel, peer in self.channels.items():
            if addr == peer:
                assert self.client is not None
                packet = struct.pack("!HH", channel, len(data)) + data
                self.server.transport.sendto(packet, self.client)
                return


class _TurnResponder(asyncio.DatagramProtocol):
    def __init__(
        self, challenge_private: bool, private_bind_delay: float | None
    ) -> None:
        self.transport: asyncio.DatagramTransport
        self.available: list[_RelaySocket] = []
        self.allocations: dict[_Address, _RelaySocket] = {}
        self.private_attempts: Counter[tuple[_Address, _Address]] = Counter()
        self.allocated = 0
        self.live_allocations = 0
        self.selected: list[str] = []
        self.accepted: set[_Address] = set()
        self.private_request_seen = asyncio.Event()
        self.refusal_sent = asyncio.Event()
        self.bind_accepted = asyncio.Event()
        self.deleted = asyncio.Event()
        self.challenge_private = challenge_private
        self.private_bind_delay = private_bind_delay

    def _send_refusal(self, packet: bytes, addr: _Address) -> None:
        if not self.transport.is_closing():
            self.transport.sendto(packet, addr)
            self.refusal_sent.set()

    def datagram_received(self, data: bytes, addr: _Address) -> None:
        if turn.is_channel_data(data):
            channel, length = struct.unpack_from("!HH", data)
            relay = self.allocations[addr]
            peer = relay.channels[channel]
            assert peer[0] == _LOOPBACK[0]
            relay.transport.sendto(data[4 : 4 + length], peer)
            return

        request = stun.parse_message(data)
        attrs = request.attributes
        method = request.message_method
        response_class = stun.Class.RESPONSE
        response_attrs: dict[str, Any] = {}
        authenticated = "USERNAME" in attrs
        if authenticated:
            assert request.check_message_integrity(_KEY)
        refused = False
        sign = authenticated

        if method == stun.Method.ALLOCATE:
            if authenticated:
                relay = self.allocations.get(addr)
                if relay is None:
                    relay = self.available.pop()
                    relay.client = addr
                    self.allocations[addr] = relay
                    self.allocated += 1
                response_attrs = {
                    "XOR-MAPPED-ADDRESS": addr,
                    "XOR-RELAYED-ADDRESS": relay.transport.get_extra_info("sockname"),
                    "LIFETIME": 600,
                }
            else:
                response_class = stun.Class.ERROR
                response_attrs = {
                    "ERROR-CODE": (401, "Unauthorized"),
                    "REALM": _REALM,
                    "NONCE": _NONCE,
                }
        elif method == stun.Method.CHANNEL_BIND:
            assert authenticated
            peer = attrs["XOR-PEER-ADDRESS"]
            refused = peer[0].startswith("10.")
            if refused:
                self.private_attempts[addr, peer] += 1
                self.private_request_seen.set()
                if self.private_bind_delay is None:
                    return
                response_class = stun.Class.ERROR
                # As captured from the real relay: empty reason, no NONCE, no REALM.
                response_attrs = {"ERROR-CODE": (401, "")}
                if self.challenge_private and self.private_attempts[addr, peer] == 1:
                    response_attrs.update(NONCE=_NEXT_NONCE, REALM=_REALM)
                else:
                    if self.challenge_private:
                        assert attrs["NONCE"] == _NEXT_NONCE
                    sign = False
            else:
                self.allocations[addr].channels[attrs["CHANNEL-NUMBER"]] = peer
                self.accepted.add(peer)
        else:
            assert method == stun.Method.REFRESH and authenticated
            lifetime = attrs["LIFETIME"]
            response_attrs = {"LIFETIME": lifetime}
            if lifetime == 0:
                self.allocations.pop(addr).transport.close()
                self.deleted.set()

        response = stun.Message(
            method, response_class, request.transaction_id, response_attrs
        )
        if sign:
            response.add_message_integrity(_KEY)
        if refused and "NONCE" not in response_attrs:
            if self.private_bind_delay:
                asyncio.get_running_loop().call_later(
                    self.private_bind_delay, self._send_refusal, bytes(response), addr
                )
            else:
                self._send_refusal(bytes(response), addr)
            return
        self.transport.sendto(bytes(response), addr)
        if method == stun.Method.CHANNEL_BIND and not refused:
            self.bind_accepted.set()

    async def assert_no_deletion(self) -> None:
        await self.deleted.wait()
        pytest.fail(
            f"TURN allocation deleted before teardown, attempts={self.private_attempts}"
        )


def _private_candidate(index: int = 0) -> Any:
    return ice.Candidate(
        foundation=f"private-host-{index}",
        component=1,
        transport="udp",
        priority=2130706431 - index,
        host=_PRIVATE_PEER[0],
        port=_PRIVATE_PEER[1] + index,
        type="host",
    )


async def _dial(
    refused: str,
    *,
    challenge_private: bool = False,
    private_count: int = 1,
    private_bind_delay: float | None = 0,
    connected: asyncio.Event | None = None,
) -> tuple[_TurnResponder, list[Any]]:
    """Connect two relay-only peers; ``refused`` names who sees the private one."""
    install_ice_gathering_policy()
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    server = _TurnResponder(challenge_private, private_bind_delay)
    try:
        async with AsyncExitStack() as cleanup, asyncio.timeout(10):
            server.transport, _ = await loop.create_datagram_endpoint(
                lambda: server, local_addr=_LOOPBACK
            )
            cleanup.callback(server.transport.close)
            for _ in range(2):
                relay = _RelaySocket(server)
                relay.transport, _ = await loop.create_datagram_endpoint(
                    lambda: relay, local_addr=_LOOPBACK
                )
                cleanup.callback(relay.transport.close)
                server.available.append(relay)

            peers = []
            for controlling in (True, False):
                connection = ice.Connection(
                    ice_controlling=controlling,
                    transport_policy=ice.TransportPolicy.RELAY,
                    turn_server=server.transport.get_extra_info("sockname"),
                    turn_username="user",
                    turn_password="pw",
                )
                cleanup.push_async_callback(connection.close)
                peers.append(connection)
            offerer, answerer = peers
            with apply_ice_gathering_policy():
                async with asyncio.TaskGroup() as gather:
                    gather.create_task(offerer.gather_candidates())
                    gather.create_task(answerer.gather_candidates())
            (offerer_relay,) = offerer.local_candidates
            (answerer_relay,) = answerer.local_candidates
            assert offerer_relay.type == answerer_relay.type == "relay"
            assert _private_candidate(private_count - 1).priority > max(
                offerer_relay.priority, answerer_relay.priority
            )

            sees_private = {
                "answerer": [answerer],
                "offerer": [offerer],
                "both": [offerer, answerer],
            }[refused]
            for connection in sees_private:
                for index in range(private_count):
                    await connection.add_remote_candidate(_private_candidate(index))
            public_addr = None
            if challenge_private:
                public_socket, _ = await loop.create_datagram_endpoint(
                    asyncio.DatagramProtocol, local_addr=_LOOPBACK
                )
                cleanup.callback(public_socket.close)
                public_addr = public_socket.get_extra_info("sockname")
                await sees_private[0].add_remote_candidate(
                    ice.Candidate(
                        foundation="public-peer",
                        component=1,
                        transport="udp",
                        priority=_private_candidate().priority - 1,
                        host=public_addr[0],
                        port=public_addr[1],
                        type="srflx",
                    )
                )
            for local, remote, candidate in (
                (offerer, answerer, answerer_relay),
                (answerer, offerer, offerer_relay),
            ):
                local.remote_username = remote.local_username
                local.remote_password = remote.local_password
                await local.add_remote_candidate(candidate)
                await local.add_remote_candidate(None)

            async with asyncio.TaskGroup() as checks:
                deletion = checks.create_task(server.assert_no_deletion())
                first = checks.create_task(sees_private[0].connect())
                second_peer = offerer if sees_private[0] is answerer else answerer
                # An incoming check from the second peer can win nomination.
                if refused != "both":
                    if private_bind_delay is None:
                        await server.private_request_seen.wait()
                    else:
                        await server.refusal_sent.wait()
                if public_addr is not None:
                    await server.bind_accepted.wait()
                    assert public_addr in server.accepted
                await second_peer.connect()
                await first
                if connected is not None:
                    connected.set()
                await offerer.send(b"through both relays")
                assert await answerer.recv() == b"through both relays"
                await answerer.send(b"and back")
                assert await offerer.recv() == b"and back"
                assert not server.deleted.is_set()
                server.live_allocations = len(server.allocations)
                server.selected = [
                    peer._nominated[1].local_candidate.type  # noqa: SLF001
                    for peer in peers
                ]
                deletion.cancel()

            expected = {
                (offerer_relay.host, offerer_relay.port),
                (answerer_relay.host, answerer_relay.port),
            }
            if public_addr is not None:
                expected.add(public_addr)
            assert server.accepted == expected
            assert len(server.private_attempts) == len(sees_private) * private_count
        next_turn = loop.create_future()
        loop.call_soon(next_turn.set_result, None)
        await next_turn
        gc.collect()
    finally:
        loop.set_exception_handler(previous_handler)
    return server, unhandled


@pytest.mark.timeout(15)
@pytest.mark.parametrize("refused", ["answerer", "offerer", "both"])
async def test_relay_connects_after_private_peer_refusal(refused: str) -> None:
    server, _ = await _dial(refused)
    assert server.selected == ["relay", "relay"]
    # One allocation for each peer, and both still the ones made while gathering.
    assert (server.allocated, server.live_allocations) == (2, 2)


@pytest.mark.timeout(15)
@pytest.mark.parametrize(
    ("private_count", "private_bind_delay"),
    [(9, 0.25), (1, None)],
    ids=["nine-delayed-refusals", "silent-private-peer"],
)
async def test_relay_connects_after_slow_private_binds(
    virtual_clock: VirtualClock, private_count: int, private_bind_delay: float | None
) -> None:
    connected = asyncio.Event()
    dial = asyncio.create_task(
        _dial(
            "offerer",
            private_count=private_count,
            private_bind_delay=private_bind_delay,
            connected=connected,
        )
    )
    try:
        # Only the connect waits on timers; the data exchange is real loopback I/O,
        # which a clock that keeps advancing would outrun.
        await virtual_clock.elapse_until(
            lambda: connected.is_set() or dial.done(),
            limit=10,
            description="relay dial",
        )
        _, unhandled = await dial
        assert not unhandled, unhandled
    finally:
        dial.cancel()
        await asyncio.gather(dial, return_exceptions=True)


@pytest.mark.timeout(15)
async def test_relay_connects_after_private_peer_refusal_on_nonce_retry() -> None:
    server, unhandled = await _dial("offerer", challenge_private=True)
    attempts = server.private_attempts
    assert [(peer, count) for (_, peer), count in attempts.items()] == [
        (_PRIVATE_PEER, 2)
    ]
    assert not unhandled, unhandled


@pytest.mark.timeout(15)
@pytest.mark.parametrize("refused", ["answerer", "offerer", "both"])
async def test_refused_peer_is_not_looped_and_leaves_no_task_error(
    refused: str,
) -> None:
    server, unhandled = await _dial(refused)
    attempts = server.private_attempts
    assert all(
        peer == _PRIVATE_PEER and count <= 2 for (_, peer), count in attempts.items()
    ), attempts
    assert not unhandled, unhandled

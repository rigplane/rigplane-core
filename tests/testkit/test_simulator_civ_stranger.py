"""A client of another fake cannot take this fake's CI-V stream (MOR-5560).

Fakes get their ports from the kernel, so a client that still dials a fake
that is gone can reach the fake that was given the port next.
"""

from __future__ import annotations

import pytest

from rigplane.core.auth import build_conninfo_packet
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane.transport import IcomCivTransport, IcomTransport
from rigplane_testkit.icom import MockIcomRadio

_READ_SCOPE_ON = bytes.fromhex("fe fe 98 e0 27 10 fd")


@pytest.mark.mock_integration
async def test_client_of_another_fake_does_not_take_the_scope_stream(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sim = MockIcomRadio(scope_stream=True)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
    )
    stranger = IcomCivTransport()
    stranger_control = IcomTransport()
    try:
        await radio.connect()
        owner = sim._civ_owner_addr
        # A conninfo without a login declares nothing: with no port in it,
        # it would otherwise let every socket of this address in.
        await stranger_control.connect("127.0.0.1", sim.control_port)
        await stranger_control.send_tracked(
            build_conninfo_packet(
                sender_id=stranger_control.my_id,
                receiver_id=stranger_control.remote_id,
                username="testuser",
                token=0,
                tok_request=0,
                radio_name="",
                mac_address=bytes(6),
            )
        )
        while len(await stranger_control.receive_packet()) != 0x50:
            pass  # up to the status that answers the conninfo
        await stranger.connect("127.0.0.1", sim.civ_port)
        await radio._control_phase._send_open_close_on_transport(
            stranger, send_seq=1, open_stream=True
        )
        await await_until(
            lambda: (
                sim.civ_openclose_history[-1]["decision"] == "ignored_stranger_open"
            ),
            description="the fake's decision on the stranger's open",
        )
        assert "never logged in here" in caplog.text
        assert sim._civ_owner_addr == owner
        reply = await radio._send_civ_raw(_READ_SCOPE_ON)
        assert reply is not None
        assert (reply.command, reply.sub) == (0x27, 0x10)
    finally:
        await stranger.disconnect()
        await stranger_control.disconnect()
        await radio.disconnect()
        await sim.stop()


@pytest.mark.mock_integration
async def test_a_disconnected_clients_port_is_a_stranger_again() -> None:
    sim = MockIcomRadio(scope_stream=True)
    await sim.start()
    first, second = (
        IcomRadio(
            "127.0.0.1",
            port=sim.control_port,
            username="testuser",
            password="testpass",
            model="IC-7610",
        )
        for _ in range(2)
    )
    stranger = IcomCivTransport()
    try:
        await first.connect()
        assert sim._civ_owner_addr is not None
        freed_port = sim._civ_owner_addr[1]
        await first.disconnect()
        # Held from here on, so the next client cannot be given it.
        await stranger.connect("127.0.0.1", sim.civ_port, local_port=freed_port)
        await second.connect()
        owner = sim._civ_owner_addr
        await second._control_phase._send_open_close_on_transport(
            stranger, send_seq=1, open_stream=True
        )
        await await_until(
            lambda: (
                sim.civ_openclose_history[-1]["decision"] == "ignored_stranger_open"
            ),
            description="the fake's decision on the reused port's open",
        )
        assert sim._civ_owner_addr == owner
    finally:
        await stranger.disconnect()
        await second.disconnect()
        await first.disconnect()
        await sim.stop()

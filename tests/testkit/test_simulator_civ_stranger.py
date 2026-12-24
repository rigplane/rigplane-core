"""A client of another fake cannot take this fake's CI-V stream (MOR-5560).

Fakes get their ports from the kernel, so a client that still dials a fake
that is gone can reach the fake that was given the port next.
"""

from __future__ import annotations

import pytest

from rigplane.core.exceptions import DiscoveryTimeout
from rigplane.runtime.radio import IcomRadio
from rigplane.transport import IcomCivTransport
from rigplane_testkit.icom import MockIcomRadio

_READ_SCOPE_ON = bytes.fromhex("fe fe 98 e0 27 10 fd")


@pytest.mark.mock_integration
async def test_client_of_another_fake_does_not_take_the_scope_stream(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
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
    try:
        await radio.connect()
        owner = sim._civ_owner_addr
        monkeypatch.setattr("rigplane.core.transport.DISCOVERY_TIMEOUT", 0.05)
        with pytest.raises(DiscoveryTimeout):  # the port is as good as dead to it
            await stranger.connect("127.0.0.1", sim.civ_port)
        assert "never logged in here" in caplog.text
        assert sim._civ_owner_addr == owner
        reply = await radio._send_civ_raw(_READ_SCOPE_ON)
        assert reply is not None
        assert (reply.command, reply.sub) == (0x27, 0x10)
    finally:
        await stranger.disconnect()
        await radio.disconnect()
        await sim.stop()

"""A restart whose first control discovery the radio ignores (MOR-6463).

After a clean disconnect a radio can ignore control discovery for about ten
seconds: longer than one discovery, and with no session held and no busy
answer given. The simulator's dark window after a clean disconnect is that
radio. The discovery timeout is shortened so one unanswered discovery takes
0.5 s; the pauses between attempts stay at their production values.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest

from rigplane.core import transport
from rigplane.radio import IcomRadio
from rigplane.runtime._connection_state import RadioConnectionState

from rigplane_testkit.icom import MockIcomRadio


def _client(sim: MockIcomRadio) -> IcomRadio:
    return IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        timeout=5.0,
        model="IC-705",
    )


@pytest.mark.realtime(reason="real UDP sockets and dark window of the simulator")
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_restart_connects_as_soon_as_discovery_is_answered(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(transport, "DISCOVERY_TIMEOUT", 0.05)
    sim = MockIcomRadio(single_owner=True)
    await sim.start()
    first, second = _client(sim), _client(sim)
    try:
        with (
            caplog.at_level(logging.INFO),
            patch(
                "rigplane._control_phase.wait_for_radio_startup_ready",
                new=AsyncMock(),
            ),
            patch("rigplane.radio.CoreRadio._fetch_initial_state", new=AsyncMock()),
        ):
            await first.connect()
            await first.disconnect()
            assert not sim.session_held
            logins = sim.login_count

            # Dark for longer than one whole discovery, then normal.
            sim.reboot(at=0.0, down_for=0.8, busy_for=0.0)
            await asyncio.sleep(0.05)
            await asyncio.wait_for(second.connect(), timeout=10.0)

        assert second.conn_state is RadioConnectionState.CONNECTED
        assert sim.login_count == logins + 1
        lines = [record.getMessage() for record in caplog.records]
        assert "discovery attempt 1/9 got no answer" in lines
        assert not any("busy" in line.lower() for line in lines)
    finally:
        await second.disconnect()
        await first.disconnect()
        await sim.stop()

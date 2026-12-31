# mypy: disable-error-code=untyped-decorator
"""MOR-6926: what a PTT-off that was not read before a WebRTC close leaves behind.

A WebRTC rigctl channel drops its unread lines when the peer goes. The close
itself ends what the channel keyed.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest

from rigplane.rigctld.server import RigctldServer
from rigplane.runtime.managed_tx_state import ActuationOperation, ManagedTxOutcome
from rigplane.testing.timing import VirtualClock
from rigplane.web.handlers.rigctl import RigctlChannelHandler
from rigplane.web.transport import Connection
from test_rigctl_ws_channel import _OWNER, _PEER, _FakeWs, _send
from test_rigctld_managed_ingress_scheduling import managed as managed_ingress  # noqa: F401

pytestmark = pytest.mark.timeout(30)

_ON = ActuationOperation.PTT_ON
_OFF = ActuationOperation.FORCE_RECEIVE


class _FakeDataChannel(_FakeWs):
    def is_alive(self) -> bool:
        return True

    def abort(self) -> None:
        self.inbox.put_nowait(None)


def _channel(server: RigctldServer, ws: _FakeDataChannel) -> asyncio.Task[None]:
    handler = RigctlChannelHandler(
        cast(Connection, ws), server.open_channel, _OWNER, _PEER, datachannel=True
    )
    return asyncio.create_task(handler.run())


def _hold_reads(server: RigctldServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop reads no further line until the channel is gone."""

    async def wait_for_eof(reader: Any) -> bytes | None:
        await reader._eof.wait()  # noqa: SLF001
        return None

    monkeypatch.setattr(server, "_readline", wait_for_eof)


@pytest.mark.parametrize("off_arrives", [True, False], ids=["unread-off", "no-off"])
async def test_the_close_ends_what_the_channel_keyed(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    off_arrives: bool,
) -> None:
    rig = managed_ingress
    ws = _FakeDataChannel()
    # The read after ``T 1`` is the one that never gets to see the off.
    readline, lines = rig.server._readline, 0  # noqa: SLF001

    async def one_line(reader: Any) -> bytes | None:
        nonlocal lines
        lines += 1
        if lines > 1:
            await reader._eof.wait()  # noqa: SLF001
            return None
        return cast("bytes | None", await readline(reader))

    monkeypatch.setattr(rig.server, "_readline", one_line)
    run = _channel(rig.server, ws)
    try:
        _send(ws, "T 1\n")
        await virtual_clock.elapse(0)
        assert rig.authority.tx_holder_nowait() == _OWNER
        if off_arrives:
            _send(ws, "T 0\n")
            await virtual_clock.elapse(0)
            assert rig.authority.tx_holder_nowait() == _OWNER
        ws.inbox.put_nowait(None)
        await virtual_clock.elapse(0)
        assert rig.authority.tx_holder_nowait() is None
        assert [effect.operation for effect in rig.lane.effects] == [_ON, _OFF]
    finally:
        ws.inbox.put_nowait(None)
        await asyncio.gather(run, return_exceptions=True)


async def test_a_key_and_an_off_lost_together_key_nothing(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
) -> None:
    rig = managed_ingress
    ws = _FakeDataChannel()
    run = _channel(rig.server, ws)
    try:
        _send(ws, "T 1\nT 0\n")
        ws.inbox.put_nowait(None)
        await virtual_clock.elapse(5)
        assert rig.authority.tx_holder_nowait() is None
        assert _ON not in [effect.operation for effect in rig.lane.effects]
    finally:
        ws.inbox.put_nowait(None)
        await asyncio.gather(run, return_exceptions=True)


async def test_an_unread_off_leaves_the_windows_own_transmission(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one thing the lost line would have ended: a key of the page."""
    rig = managed_ingress
    receipt = await rig.authority.submit_ptt(True, _OWNER)
    assert receipt.outcome is ManagedTxOutcome.ACCEPTED
    await receipt.wait_settlement()
    _hold_reads(rig.server, monkeypatch)
    ws = _FakeDataChannel()
    run = _channel(rig.server, ws)
    try:
        _send(ws, "T 0\n")
        await virtual_clock.elapse(0)
        ws.inbox.put_nowait(None)
        await virtual_clock.elapse(0)
        assert rig.authority.tx_holder_nowait() == _OWNER
        # The page ends its own key as ever.
        await (await rig.authority.submit_ptt(False, _OWNER)).wait_settlement()
        assert rig.authority.tx_holder_nowait() is None
    finally:
        ws.inbox.put_nowait(None)
        await asyncio.gather(run, return_exceptions=True)

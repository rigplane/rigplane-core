# mypy: disable-error-code=untyped-decorator
"""MOR-6926: what a PTT-off that was not read before a WebRTC close leaves behind.

A WebRTC rigctl channel drops its unread lines when the peer goes. The close
itself ends what the channel keyed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from rigplane.rigctld.server import RigctldServer
from rigplane.runtime.managed_tx_state import ActuationOperation, ManagedTxOutcome
from rigplane.testing.timing import VirtualClock
from test_rigctl_ws_channel import _OWNER, _channel, _FakeWs, _send
from test_rigctld_managed_ingress_scheduling import managed as managed_ingress  # noqa: F401

pytestmark = pytest.mark.timeout(30)

_ON = ActuationOperation.PTT_ON
_OFF = ActuationOperation.FORCE_RECEIVE


class _FakeDataChannel(_FakeWs):
    def is_alive(self) -> bool:
        return True

    def abort(self) -> None:
        self.inbox.put_nowait(None)


def _hold_reads(
    server: RigctldServer, monkeypatch: pytest.MonkeyPatch, *, after: int
) -> Callable[[], list[bytes]]:
    """Hold the read that follows ``after`` lines until the channel is gone.

    The held read is still the real one. Returns the lines received so far that
    the server has not read.
    """
    readline, left, readers = server._readline, after, []  # noqa: SLF001

    async def held(reader: Any) -> bytes | None:
        nonlocal left
        if isinstance(reader, asyncio.StreamReader):  # the fixture's own TCP client
            return await readline(reader)
        readers[:] = [reader]
        if left:
            left -= 1
        else:
            await reader._eof.wait()  # noqa: SLF001
        return await readline(reader)

    monkeypatch.setattr(server, "_readline", held)
    return lambda: [line for line, _ in readers[0]._lines]  # noqa: SLF001


async def _peer_closes(
    ws: _FakeDataChannel, run: asyncio.Task[None], clock: VirtualClock
) -> None:
    ws.inbox.put_nowait(None)
    await clock.elapse(0)
    assert run.done()
    # A close from the peer ends the channel's task by cancelling its session.
    assert run.cancelled() or run.exception() is None


@pytest.mark.parametrize("off_arrives", [True, False], ids=["unread-off", "no-off"])
async def test_the_close_ends_what_the_channel_keyed(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    off_arrives: bool,
) -> None:
    rig = managed_ingress
    ws = _FakeDataChannel()
    unread = _hold_reads(rig.server, monkeypatch, after=1)  # the key is read
    run = _channel(rig.server, ws, datachannel=True)
    try:
        _send(ws, "T 1\n")
        await virtual_clock.elapse(0)
        assert rig.authority.tx_holder_nowait() == _OWNER
        if off_arrives:
            _send(ws, "T 0\n")
            await virtual_clock.elapse(0)
            assert unread() == [b"T 0\n"]
        assert [effect.operation for effect in rig.lane.effects] == [_ON]
        await _peer_closes(ws, run, virtual_clock)
        assert rig.authority.tx_holder_nowait() is None
        assert [effect.operation for effect in rig.lane.effects] == [_ON, _OFF]
    finally:
        ws.inbox.put_nowait(None)
        await asyncio.gather(run, return_exceptions=True)


async def test_a_key_and_an_off_lost_together_key_nothing(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = managed_ingress
    ws = _FakeDataChannel()
    unread = _hold_reads(rig.server, monkeypatch, after=0)
    run = _channel(rig.server, ws, datachannel=True)
    try:
        _send(ws, "T 1\nT 0\n")
        await virtual_clock.elapse(0)
        assert unread() == [b"T 1\n", b"T 0\n"]
        await _peer_closes(ws, run, virtual_clock)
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
    """The lost line would have ended a key of the page; the close does not."""
    rig = managed_ingress
    unread = _hold_reads(rig.server, monkeypatch, after=0)
    ws = _FakeDataChannel()
    run = _channel(rig.server, ws, datachannel=True)
    try:
        receipt = await rig.authority.submit_ptt(True, _OWNER)
        assert receipt.outcome is ManagedTxOutcome.ACCEPTED
        await receipt.wait_settlement()
        _send(ws, "T 0\n")
        await virtual_clock.elapse(0)
        assert unread() == [b"T 0\n"]
        await _peer_closes(ws, run, virtual_clock)
        assert rig.authority.tx_holder_nowait() == _OWNER
        assert _OFF not in [effect.operation for effect in rig.lane.effects]
    finally:
        ws.inbox.put_nowait(None)
        await asyncio.gather(run, return_exceptions=True)
        # The page ends its own key as ever.
        await (await rig.authority.submit_ptt(False, _OWNER)).wait_settlement()
    assert rig.authority.tx_holder_nowait() is None

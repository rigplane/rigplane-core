"""MOR-7065: two TCI programs over the whole stack, real sockets, real poll.

Whatever one program does, both end up with the transmit state the radio is
in, whichever way the radio confirms a write.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from integration.test_tx_under_fault_matrix import (
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
)
from test_tci_server_sockets import RawClient

from rigplane.runtime.managed_tx_authority import ReleaseVerdict
from rigplane.tci_adapter.server import TciAdapterServer
from rigplane.testing.timing import await_until
from rigplane.ws import WS_OP_PING, WS_OP_PONG

pytestmark = pytest.mark.mock_integration

_ON, _OFF = "trx:0,true;", "trx:0,false;"


class _Program:
    """One TCI client; ``told`` is every ``trx`` line it received, in order."""

    def __init__(self, client: RawClient) -> None:
        self._client = client
        self.told: list[str] = []
        self._reading = asyncio.create_task(self._read())

    async def _read(self) -> None:
        while True:
            opcode, payload = await self._client.next_frame(timeout=60)
            if opcode == WS_OP_PING:
                await self._client._send(WS_OP_PONG, payload)  # noqa: SLF001
            elif payload.startswith(b"trx:"):
                self.told.append(payload.decode())

    async def send(self, line: str) -> str:
        """Send one ``trx`` command and return the next ``trx`` line."""
        before = len(self.told)
        await self._client.send_text(line)
        await await_until(
            lambda: len(self.told) > before, timeout=5, description=f"answer to {line}"
        )
        return self.told[before]

    async def until(self, last: str, *, timeout: float = 10) -> None:
        await await_until(
            lambda: bool(self.told) and self.told[-1] == last,
            timeout=timeout,
            description=f"the program to be told {last}",
        )

    async def close(self) -> None:
        self._reading.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._reading
        self._client.writer.close()


def _ptt_answers(sim: Any, monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Let a test silence the radio's own answers to the PTT read."""
    dispatch, silent = sim._dispatch_civ, False  # noqa: SLF001

    def answer(cmd: int, payload: bytes, from_addr: int) -> bytes | None:
        reply = dispatch(cmd, payload, from_addr)
        return None if silent and (cmd, payload) == (0x1C, b"\x00") else reply

    def silence(on: bool) -> None:
        nonlocal silent
        silent = on

    monkeypatch.setattr(sim, "_dispatch_civ", answer)
    return silence


@asynccontextmanager
async def _keyed(tmp_path: Path, confirmation: str) -> AsyncIterator[SimpleNamespace]:
    """Two connected programs; the first one's key is on the air."""
    stack = await _stand_up_stack(
        tmp_path,
        loss="hold",
        tot_seconds=60,
        unsolicited=False,
        sim_options={"write_confirmation": confirmation},
    )
    server = TciAdapterServer(
        radio=stack.radio,
        state_store=stack.web.command_state_store,
        port=0,
        managed_tx_authority=stack.composition.authority,
        command_queue=stack.web.command_queue,
        command_service=stack.web.command_service,
    )
    programs: list[_Program] = []
    try:
        await _wait_ptt_observed(stack.web, 20)
        await server.start()
        for _ in range(2):
            programs.append(_Program(await RawClient.connect(server.bound_port)))
            await programs[-1].until(_OFF)
        first, second = programs
        assert await first.send(_ON) == _ON
        await _wait_ptt(stack.sim, True, 5)
        await second.until(_ON)
        yield SimpleNamespace(
            sim=stack.sim,
            radio=stack.radio,
            authority=stack.composition.authority,
            first=first,
            second=second,
        )
    finally:
        stack.sim.ignored_civ_commands.clear()
        for program in programs:
            await program.close()
        await server.stop()
        await _tear_down_stack(stack)


async def _checked(tci: SimpleNamespace) -> ReleaseVerdict:
    """The authority's check of the last release, about a second after it."""
    release = tci.authority.snapshot_nowait
    await await_until(
        lambda: release().last_release is not None,
        timeout=10,
        description="the check of the release",
    )
    return release().last_release.verdict


@pytest.mark.realtime(reason="real UDP simulator, real sockets and poll timing")
@pytest.mark.parametrize("confirmation", ["echo", "ack"])
async def test_a_normal_over_tells_both_programs_each_change_only(
    confirmation: str, tmp_path: Path
) -> None:
    async with _keyed(tmp_path, confirmation) as tci:
        await asyncio.sleep(1.5)  # held over the check of the key and many polls
        assert set(tci.first.told[1:]) == {_ON}
        assert set(tci.second.told[1:]) == {_ON}
        for program in (tci.first, tci.second):
            program.told.clear()

        assert await tci.first.send(_OFF) == _OFF
        await tci.second.until(_OFF)
        assert await tci.second.send("trx:0;") == _OFF
        await _wait_ptt(tci.sim, False, 5)

        assert await _checked(tci) is ReleaseVerdict.CONFIRMED
        await asyncio.sleep(0.5)
        assert set(tci.first.told + tci.second.told) == {_OFF}


@pytest.mark.realtime(reason="real UDP simulator, real sockets and poll timing")
@pytest.mark.parametrize("confirmation", ["echo", "ack"])
@pytest.mark.parametrize("answers_late", [False, True], ids=["in-time", "late"])
async def test_both_programs_are_told_that_the_radio_kept_transmitting(
    confirmation: str,
    answers_late: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``late``: the radio's first own answer comes after the release was checked."""
    async with _keyed(tmp_path, confirmation) as tci:
        silence = _ptt_answers(tci.sim, monkeypatch)
        silence(answers_late)
        if answers_late:
            # With the PTT reads silent only the OFF's ACK can confirm the
            # release, and Core takes it only if no ACK was ambiguous shortly
            # before (MOR-2860). Background polling makes that a matter of
            # timing, which is not what this row is about (MOR-7190).
            tracker = tci.radio._civ_request_tracker  # noqa: SLF001
            monkeypatch.setattr(tracker, "note_ack_unclaimed", lambda: None)
            monkeypatch.setattr(tracker, "_ack_unclaimed_at", None)
        tci.sim.ignored_civ_commands.add((0x1C, 0x00))

        assert await tci.first.send(_OFF) == _OFF
        await tci.second.until(_OFF)
        verdict = await _checked(tci)
        if answers_late:
            assert verdict is ReleaseVerdict.UNVERIFIED
            assert (tci.first.told[-1], tci.second.told[-1]) == (_OFF, _OFF)
            silence(False)
        else:
            assert verdict is ReleaseVerdict.STILL_TRANSMITTING
        await tci.first.until(_ON)
        await tci.second.until(_ON)
        assert tci.sim.ptt_on

        # Said once, not at every poll; a second off has nothing to release.
        told = len(tci.second.told)
        await asyncio.sleep(1)
        assert await tci.first.send(_OFF) == _ON
        assert len(tci.second.told) == told

        tci.sim.ignored_civ_commands.clear()
        await tci.authority.submit_force_off()
        await tci.first.until(_OFF)
        await tci.second.until(_OFF)
        assert not tci.sim.ptt_on


@pytest.mark.realtime(reason="real UDP simulator, real sockets and poll timing")
async def test_an_off_from_the_other_program_ends_nothing_and_says_so(
    tmp_path: Path,
) -> None:
    async with _keyed(tmp_path, "ack") as tci:
        told = len(tci.first.told)

        assert await tci.second.send(_OFF) == _ON

        await asyncio.sleep(0.5)
        assert tci.sim.ptt_on
        assert len(tci.first.told) == told

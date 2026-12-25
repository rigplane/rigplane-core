"""MOR-6189: a PTT read lost with the CI-V session does not block the release.

The production stack of ``test_tx_under_fault_matrix._stand_up_stack`` (real
``WebServer`` + ``RigctldServer`` + managed TX authority over the
``MockIcomRadio`` LAN simulator, ``stateful_ptt=True``). Every row keys
through one of the two real ingress lanes and then drops the radio session
while one ``1C 00`` read is in flight; every force-off's ACK/NAK is kept
ambiguous from the drop on, so the authoritative readback
(``runtime/radio.py: CoreRadio.actuate``, MOR-2860) is the only way a release
can be confirmed.

The ledger pays ``1C 00`` answers oldest-read-first (``core/civ.py:
PttReplyLedger``), so a read whose answer never comes is paid by the next
read's answer, that read by the next, for as long as the poller keeps
reading. Until MOR-6189 the debt of a read outlived the session that
dispatched it: on the recovered session the ledger never emptied, the
readback answered ``not-quiescent``, the release stayed owed and the
authority repeated the PTT-off write once per retry cadence without end --
cutting a transmission nobody in Core started, and refusing the next key for
good. The generation advance now drops that debt
(``runtime/_civ_rx.py: CivRuntime.advance_generation``).

FAKE RADIO ONLY — the simulator; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

# Make tests/integration/ importable.
sys.path.insert(0, str(Path(__file__).parent))

from _tx_release_diagnostics import TxReleaseDiagnostics  # noqa: E402
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame  # noqa: E402
from rigplane.testing.timing import await_until  # noqa: E402
from rigplane_testkit.icom import MockIcomRadio  # noqa: E402
from rigplane_testkit.sim.serve import DEFAULT_KEEPALIVE_HOLD_S  # noqa: E402
from test_tx_under_fault_matrix import (  # noqa: E402
    _BUDGETS,
    _GATE_TIMEOUT_S,
    _KEY_DEADLINE_S,
    _LEASE_BUDGET_S,
    _LINK_FAULT_TOT_S,
    _RigctldKeyClient,
    _SETTLE_S,
    _Stack,
    _WsKeyClient,
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
    _wait_recovered,
    _wait_released,
)

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(
        reason="real UDP simulator, real reconnect and release timing"
    ),
]

_LANES = ("ws", "rigctld")

_KeyClient = _WsKeyClient | _RigctldKeyClient

# How often the ambiguous-ACK window is refreshed: well inside the answer
# window (``radio.py: _civ_get_timeout``, 2.0 s here), so an unclaimed write
# answer always sits inside a force-off's window.
_ACK_AMBIGUITY_PERIOD_S = 0.2

# How often the simulator's PTT is sampled in a hold window.
_SAMPLE_PERIOD_S = 0.05


@dataclass
class _Dropped:
    """A keyed stack whose session was dropped with a PTT read in flight."""

    stack: _Stack
    lane: str
    diagnostics: TxReleaseDiagnostics
    client: _KeyClient | None = None
    ambiguity: asyncio.Task[None] | None = None


async def _connect_lane_client(stack: _Stack, lane: str) -> _KeyClient:
    if lane == "ws":
        client: _KeyClient = _WsKeyClient("127.0.0.1", stack.web.port)
    else:
        client = _RigctldKeyClient("127.0.0.1", stack.rigctld_port)
    await client.connect()
    return client


async def _key(client: _KeyClient, command_id: str) -> bool:
    if isinstance(client, _WsKeyClient):
        return await client.key(command_id)
    return await client.key()


@pytest.fixture(params=_LANES)
async def dropped(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Dropped]:
    """Key through the lane, lose one PTT read with the session, drop it.

    The simulator answers everything it is asked, so the lost read is made:
    the first ``1C 00`` read to reach the simulator after the script is
    installed gets no answer, and the session ends right after. From the
    drop on, every force-off's ACK/NAK is kept ambiguous.
    """
    lane = request.param
    stack = await _stand_up_stack(
        tmp_path,
        loss="release",
        tot_seconds=_LINK_FAULT_TOT_S,
        unsolicited=False,
        # With no audio port the simulator advertises one that nobody answers,
        # so the reconnect spends 10 s on it with the command queue waiting and
        # a key sent meanwhile expires (MOR-6606).
        sim_options={
            "keepalive_hold_s": DEFAULT_KEEPALIVE_HOLD_S,
            "enable_audio": True,
        },
    )
    state = _Dropped(
        stack=stack,
        lane=lane,
        diagnostics=TxReleaseDiagnostics(stack.sim, stack.radio, monkeypatch),
    )
    try:
        sim, radio = stack.sim, stack.radio
        state.client = await _connect_lane_client(stack, lane)
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        assert await _key(state.client, "lost-reply-key"), (
            f"{lane}: the lane refused the key"
        )
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        old_token = sim.token

        async def keep_ambiguous() -> None:
            while True:
                radio._civ_request_tracker.note_ack_unclaimed()  # noqa: SLF001
                await asyncio.sleep(_ACK_AMBIGUITY_PERIOD_S)

        state.ambiguity = asyncio.ensure_future(keep_ambiguous())
        dispatch = sim._dispatch_civ  # noqa: SLF001
        lost = asyncio.Event()

        def unanswered(cmd: int, payload: bytes, sender: int) -> bytes | None:
            if cmd == 0x1C and payload == b"\x00" and not lost.is_set():
                lost.set()  # in flight when the session ends: never answered
                return None
            return dispatch(cmd, payload, sender)

        monkeypatch.setattr(sim, "_dispatch_civ", unanswered)
        await radio._civ_runtime.execute_civ_raw(  # noqa: SLF001
            build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x1C, sub=0),
            wait_response=False,
        )
        await await_until(
            lost.is_set,
            timeout=_GATE_TIMEOUT_S,
            description="the read to be lost on the wire",
        )
        assert radio._civ_runtime._ptt_reply_ledger.owed_count >= 1  # noqa: SLF001
        sim.drop_session(at=0.05, notice=True)
        await _wait_recovered(sim, radio, old_token, _BUDGETS["drop_notice"])
        # MOR-6600: managed TX is re-armed after the link is back, and a key
        # before that is refused.
        authority = stack.composition.authority
        await await_until(
            lambda: (
                radio.radio_ready
                and authority.snapshot_nowait().provider_generation is not None
            ),
            timeout=_GATE_TIMEOUT_S,
            description="managed TX to be re-armed",
        )
        yield state
    except BaseException:
        print(f"[{lane}] TX release diagnostics: {state.diagnostics.dump()}")
        raise
    finally:
        if state.ambiguity is not None:
            state.ambiguity.cancel()
            await asyncio.gather(state.ambiguity, return_exceptions=True)
        if state.client is not None:
            with contextlib.suppress(Exception):
                await state.client.close()
        await _tear_down_stack(stack)


async def _hold_ptt(
    sim: MockIcomRadio, kept: bool, window_s: float
) -> list[tuple[float, bool]]:
    """Wait ``window_s`` while the simulator's PTT must stay ``kept``.

    Returns the PTT writes that reached the wire meanwhile.
    """
    started = time.monotonic()
    while time.monotonic() - started < window_s:
        assert sim.ptt_on is kept, (
            f"simulator PTT is {sim.ptt_on} {time.monotonic() - started:.2f}s into a "
            f"{window_s:.1f}s hold; transitions={sim.ptt_transitions}; "
            f"writes={sim.ptt_set_writes}"
        )
        await asyncio.sleep(_SAMPLE_PERIOD_S)
    return [write for write in sim.ptt_set_writes if write[0] > started]


async def test_a_reply_lost_with_the_session_does_not_block_the_release(
    dropped: _Dropped,
) -> None:
    """The release is confirmed after the drop, and no retry follows it."""
    lane, sim = dropped.lane, dropped.stack.sim
    await _wait_ptt(sim, False, _LEASE_BUDGET_S)
    await _wait_released(dropped.stack.composition, detail=dropped.diagnostics.dump)
    # Two retry cadences plus one force-off attempt (``_SETTLE_S``): nothing
    # is written, so nothing can cut a transmission or re-key the radio.
    writes = await _hold_ptt(sim, False, _SETTLE_S)
    assert writes == [], f"{lane}: PTT writes after the confirmed release: {writes}"


async def test_after_a_reply_lost_with_the_session_the_next_key_holds(
    dropped: _Dropped,
) -> None:
    """The next key-down is admitted and stays keyed until its own unkey."""
    lane, stack = dropped.lane, dropped.stack
    await _wait_released(stack.composition, detail=dropped.diagnostics.dump)
    # The drop may have closed the first socket: a fresh client keys.
    await dropped.client.close()
    client = dropped.client = await _connect_lane_client(stack, lane)
    assert await _key(client, "next-key"), f"{lane}: the next key was refused"
    await _wait_ptt(stack.sim, True, _KEY_DEADLINE_S)
    writes = await _hold_ptt(stack.sim, True, _SETTLE_S)
    offs = [write for write in writes if not write[1]]
    assert offs == [], f"{lane}: PTT-off writes under the held key: {offs}"
    if isinstance(client, _WsKeyClient):
        assert (await client.command("unkey", "ptt_off")).get("ok") is True
    else:
        assert await client.unkey()
    await _wait_ptt(stack.sim, False, _LEASE_BUDGET_S)
    await _wait_released(stack.composition)


async def test_after_a_reply_lost_with_the_session_a_foreign_tx_is_not_cut(
    dropped: _Dropped,
) -> None:
    """A transmission Core did not start is not cut by release retries."""
    lane, sim = dropped.lane, dropped.stack.sim
    await _wait_released(dropped.stack.composition, detail=dropped.diagnostics.dump)
    # The operator keys the radio's own mic: no session, no wire write.
    sim._set_simulated_ptt(True, wire_set=False)  # noqa: SLF001
    try:
        writes = await _hold_ptt(sim, True, _SETTLE_S)
    finally:
        sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
    offs = [write for write in writes if not write[1]]
    assert offs == [], f"{lane}: release retries cut the operator's TX: {offs}"

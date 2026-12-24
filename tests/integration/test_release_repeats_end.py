"""MOR-6189: an owed release always ends for a radio that answers.

The production stack of ``test_tx_under_fault_matrix._stand_up_stack`` over
the ``MockIcomRadio`` LAN simulator. Whatever keeps a release from being
confirmed, its repeats stop after ``RELEASE_CONFIRM_BOUND_S`` of an answering
radio, the next key is taken at once, and a transmission Core did not start is
left alone. A PTT-off that was really lost is still sent again (MOR-2860).

The ambiguity used here is the one a session change does not clear: a
``1C 00`` read whose answer is lost while the session stays up, with the ACK of
every PTT-off unattributable.

FAKE RADIO ONLY — the simulator; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

# Make tests/integration/ importable.
sys.path.insert(0, str(Path(__file__).parent))

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame  # noqa: E402
from rigplane.runtime.managed_tx_authority import (  # noqa: E402
    RELEASE_CONFIRM_BOUND_S,
    RETRY_DELAY_S,
)
from rigplane.testing.timing import await_until  # noqa: E402
from rigplane_testkit.sim.serve import DEFAULT_KEEPALIVE_HOLD_S  # noqa: E402
from test_lost_reply_after_session_drop import (  # noqa: E402, F401
    _ACK_AMBIGUITY_PERIOD_S,
    _Dropped,
    _connect_lane_client,
    _hold_ptt,
    _key,
    _KeyClient,
    dropped,
)
from test_tx_under_fault_matrix import (  # noqa: E402
    _GATE_TIMEOUT_S,
    _KEY_DEADLINE_S,
    _LEASE_BUDGET_S,
    _LINK_FAULT_TOT_S,
    _SETTLE_S,
    _Stack,
    _WsKeyClient,
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
    _wait_released,
)

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(reason="real UDP simulator, real release timing"),
]

# A release that no readback can confirm ends by the give-up, which the
# confirmed-release grace is too short for: one repeat, a whole bound from it,
# and a repeat that sees a newer reading (about 7 s), one repeat more when the
# count starts late (MOR-6189).
_GIVE_UP_GRACE_S = RELEASE_CONFIRM_BOUND_S + 5 * RETRY_DELAY_S

_PTT_GET = b"\x00"
_PTT_OFF = b"\x00\x00"


async def _unkey(client: _KeyClient) -> None:
    if isinstance(client, _WsKeyClient):
        assert (await client.command("unkey", "ptt_off")).get("ok") is True
    else:
        assert await client.unkey()


@pytest.fixture(params=("ws", "rigctld"))
async def keyed(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[tuple[_Stack, _KeyClient]]:
    stack = await _stand_up_stack(
        tmp_path,
        loss="release",
        tot_seconds=_LINK_FAULT_TOT_S,
        unsolicited=False,
        sim_options={"keepalive_hold_s": DEFAULT_KEEPALIVE_HOLD_S},
    )
    client: _KeyClient | None = None
    try:
        client = await _connect_lane_client(stack, request.param)
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        assert await _key(client, "key")
        await _wait_ptt(stack.sim, True, _KEY_DEADLINE_S)
        yield stack, client
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        await _tear_down_stack(stack)


@contextlib.asynccontextmanager
async def _unattributable_acks(stack: _Stack) -> AsyncIterator[None]:
    async def keep() -> None:
        while True:
            stack.radio._civ_request_tracker.note_ack_unclaimed()  # noqa: SLF001
            await asyncio.sleep(_ACK_AMBIGUITY_PERIOD_S)

    task = asyncio.ensure_future(keep())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_repeats_end_and_the_operators_transmission_is_not_cut(
    keyed: tuple[_Stack, _KeyClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read lost on a live session: no readback can ever confirm."""
    stack, client = keyed
    sim, radio = stack.sim, stack.radio
    dispatch = sim._dispatch_civ  # noqa: SLF001
    lost = asyncio.Event()

    def unanswered(cmd: int, payload: bytes, sender: int) -> bytes | None:
        if cmd == 0x1C and payload == _PTT_GET and not lost.is_set():
            lost.set()
            return None
        return dispatch(cmd, payload, sender)

    async with _unattributable_acks(stack):
        monkeypatch.setattr(sim, "_dispatch_civ", unanswered)
        await radio._civ_runtime.execute_civ_raw(  # noqa: SLF001
            build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x1C, sub=0),
            wait_response=False,
        )
        await await_until(lost.is_set, timeout=_GATE_TIMEOUT_S)
        inner = stack.composition.authority._release_bound_spent_locked
        calls: list[float] = []

        def late(now: float) -> bool:  # the count starts one repeat late
            calls.append(now)
            return False if len(calls) == 1 else inner(now)

        monkeypatch.setattr(
            stack.composition.authority, "_release_bound_spent_locked", late
        )
        await _unkey(client)
        await _wait_ptt(sim, False, _LEASE_BUDGET_S)
        await _wait_released(stack.composition, grace_s=_GIVE_UP_GRACE_S)
        state = (await stack.composition.authority.snapshot()).state
        assert state.notice == "release_unconfirmed"
        assert state.last_error is None

        # The operator keys the radio's own mic: nothing cuts it.
        sim._set_simulated_ptt(True, wire_set=False)  # noqa: SLF001
        try:
            writes = await _hold_ptt(sim, True, _SETTLE_S)
        finally:
            sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
        assert writes == []
        # Core still refuses a key while it reads the radio in transmit.
        ended = time.monotonic()
        await await_until(
            lambda: stack.composition.radio_rx_since(ended),
            timeout=_GATE_TIMEOUT_S,
            description="Core to read the radio back in receive",
        )

        assert await _key(client, "next")
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        offs = [w for w in await _hold_ptt(sim, True, _SETTLE_S) if not w[1]]
        assert offs == []
        await _unkey(client)
        await _wait_ptt(sim, False, _LEASE_BUDGET_S)


@pytest.mark.parametrize("ambiguous", [False, True], ids=["plain", "ambiguous"])
async def test_a_lost_ptt_off_is_sent_again(
    keyed: tuple[_Stack, _KeyClient],
    monkeypatch: pytest.MonkeyPatch,
    ambiguous: bool,
) -> None:
    stack, client = keyed
    sim = stack.sim
    dispatch = sim._dispatch_civ  # noqa: SLF001
    swallowed: list[bytes] = []

    def lose_the_first_off(cmd: int, payload: bytes, sender: int) -> bytes | None:
        if cmd == 0x1C and payload == _PTT_OFF and not swallowed:
            swallowed.append(payload)
            return None
        return dispatch(cmd, payload, sender)

    async with _unattributable_acks(stack) if ambiguous else contextlib.nullcontext():
        monkeypatch.setattr(sim, "_dispatch_civ", lose_the_first_off)
        await _unkey(client)
        await _wait_ptt(sim, False, _LEASE_BUDGET_S)
        assert swallowed
        await _wait_released(stack.composition)


async def test_ptt_silence_longer_than_the_bound_does_not_end_the_repeats(
    keyed: tuple[_Stack, _KeyClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-2860: nothing about PTT is answered, the session stays up."""
    stack, client = keyed
    sim = stack.sim
    dispatch = sim._dispatch_civ  # noqa: SLF001
    silent = True

    def deaf_to_ptt(cmd: int, payload: bytes, sender: int) -> bytes | None:
        if silent and cmd == 0x1C and payload[:1] == _PTT_GET:
            return None
        return dispatch(cmd, payload, sender)

    monkeypatch.setattr(sim, "_dispatch_civ", deaf_to_ptt)
    await _unkey(client)
    await asyncio.sleep(8.0)  # past RELEASE_CONFIRM_BOUND_S
    assert sim.ptt_on
    assert (await stack.composition.authority.snapshot()).state.release_required
    silent = False
    await _wait_ptt(sim, False, _LEASE_BUDGET_S)
    await _wait_released(stack.composition)


async def test_a_key_pressed_before_the_release_is_confirmed_is_taken(
    dropped: _Dropped,  # noqa: F811
) -> None:
    """Right after a reconnect the readback cannot confirm yet."""
    lane, sim = dropped.lane, dropped.stack.sim
    await dropped.client.close()
    client = dropped.client = await _connect_lane_client(dropped.stack, lane)
    assert await _key(client, "early-key"), f"{lane}: the key was refused"
    await _wait_ptt(sim, True, _KEY_DEADLINE_S)
    offs = [w for w in await _hold_ptt(sim, True, _SETTLE_S) if not w[1]]
    assert offs == [], f"{lane}: PTT-off writes under the held key: {offs}"
    await _unkey(client)
    await _wait_ptt(sim, False, _LEASE_BUDGET_S)

from __future__ import annotations

import asyncio
from collections import deque

import pytest
from integration.test_tx_under_fault_matrix import (
    _RELEASE_DEBT_GRACE_S,
    _WsKeyClient,
    _http_json,
    _stand_up_stack,
    _tear_down_stack,
)

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.runtime import radio as radio_module
from rigplane.runtime._civ_rx import _PttReadContext
from rigplane.runtime.managed_tx_state import ManagedTxIntentKind
from rigplane.runtime.radio import CoreRadio
from rigplane.testing.timing import VirtualClock, await_until

pytestmark = pytest.mark.mock_integration


@pytest.fixture
async def api(tmp_path, monkeypatch, virtual_clock: VirtualClock):
    # virtual_clock owns this test's loop, so loop timers only fire via
    # clock.elapse() while real events (sockets, worker threads) arrive
    # through await_until. Two seams keep the stack progressing without
    # wall-clock waits: the CI-V politeness gap is zeroed at construction
    # (rapid send pairs would otherwise park on a frozen pacing sleep; the
    # frames and their order are unchanged), and the controller session
    # reads the shared virtual clock (total advance stays near ~2 s here,
    # far from the 6 s session TTL, so the session never expires mid-test).
    monkeypatch.setenv("ICOM_CIV_MIN_INTERVAL_MS", "0")
    stack = await _stand_up_stack(
        tmp_path, loss="hold", tot_seconds=30, unsolicited=False
    )
    client = None
    try:
        # Same predicate _wait_ptt_observed used: the first observation of
        # the PTT field. The poller sends its first query wave before any
        # pacing sleep, so the observation arrives through loop turns and
        # needs no driven timer.
        ptt_path = FieldPath.global_("tx_state", "ptt")

        def _ptt_field_observed() -> bool:
            try:
                stack.web.command_state_store.snapshot().field(ptt_path)
            except KeyError:
                return False
            return True

        await await_until(
            _ptt_field_observed,
            timeout=20,
            description="the poller to observe the PTT field",
        )
        stack.web._controller._clock = virtual_clock
        status, grant = await _http_json(
            stack.web.port, "POST", "/api/v1/controller", {"kind": "pro"}
        )
        assert status == 201
        client = _WsKeyClient("127.0.0.1", stack.web.port, grant["controller_key"])
        await client.connect()
        stack.radio._civ_get_timeout = 0.5
        monkeypatch.setattr(radio_module, "TX_READ_DEADLINE_SECONDS", 1)
        monkeypatch.setattr(CoreRadio, "_PTT_READBACK_SETTLE_S", 0.001)
        script = {
            "case": None,
            "armed": False,
            "b": None,
            "a_owner": lambda: True,
            "held": [],
        }
        read_sent, off_sent = asyncio.Event(), asyncio.Event()
        runtime, pending = stack.radio._civ_runtime, deque()
        await await_until(
            runtime._ptt_reply_ledger.eligible,
            timeout=5,
            description="the PTT reply ledger to become eligible",
        )
        note_dispatch = runtime._note_ptt_dispatch

        def observe(frame, is_current=None):
            entry = note_dispatch(frame, is_current)
            if entry is not None:
                pending.append(is_current)
                if is_current is script["a_owner"]:
                    script["a"] = entry
                if isinstance(is_current, _PttReadContext):
                    script["b"] = entry
            return entry

        monkeypatch.setattr(runtime, "_note_ptt_dispatch", observe)
        dispatch = stack.sim._dispatch_civ

        def scripted(cmd, payload, sender):
            response = dispatch(cmd, payload, sender)
            owner = pending.popleft() if cmd == 0x1C and payload == b"\x00" else None
            if script["armed"] and cmd == 0x1C:
                if payload == b"\x00\x00":
                    off_sent.set()
                    return None
                if payload == b"\x00":
                    if isinstance(owner, _PttReadContext) or owner is script["a_owner"]:
                        read_sent.set()
                    if script["case"] in (
                        "earlier-silent-read",
                        "earlier-late-read",
                    ) or (
                        script["case"] == "key-during-confirmation"
                        and script["b"] is not None
                    ):
                        if not isinstance(owner, _PttReadContext):
                            script["held"].append(response)
                        return None
            return response

        monkeypatch.setattr(stack.sim, "_dispatch_civ", scripted)
        yield stack, client, script, read_sent, off_sent
    finally:
        if client is not None:
            await client.close()
        await _tear_down_stack(stack)


@pytest.mark.parametrize(
    "case",
    [
        "clean-rx",
        "earlier-silent-read",
        "earlier-late-read",
        "key-during-confirmation",
    ],
)
@pytest.mark.timeout(120)
async def test_release_readback_through_http_and_websocket(
    api, case, monkeypatch, virtual_clock: VirtualClock
):
    """Release readback outcomes through the HTTP/WS control path.

    MOR-4384 T8: an older identical fire-and-forget PTT read A. When A's
    answer is lost (``earlier-silent-read``) the release ends in the safe
    unverifiable outcome: A stays owed, the readback is never sent, and
    the release stays required. When A's answer only arrives late, after
    the newer ``ptt_off`` is on the wire (``earlier-late-read``), it lands
    on A's own request, and the readback verifies the release.
    """
    stack, client, script, read_sent, off_sent = api
    runtime, authority = stack.radio._civ_runtime, stack.composition.authority
    assert await client.key("first")
    await await_until(
        lambda: stack.sim.ptt_on is True,
        timeout=1,
        description="the simulator to report keyed",
    )
    script["armed"] = True
    script["case"] = case
    if case in ("earlier-silent-read", "earlier-late-read"):
        ledger = runtime._ptt_reply_ledger
        await runtime.execute_civ_raw(
            build_civ_frame(stack.radio._radio_addr, CONTROLLER_ADDR, 0x1C, sub=0),
            wait_response=False,
            is_current=script["a_owner"],
        )
        a = script["a"]
        assert a.dispatched_at is not None
        if case == "earlier-silent-read":
            monkeypatch.setattr(ledger, "_clock", lambda: a.dispatched_at)
            monkeypatch.setattr(authority._wakeup, "_clock", ledger._clock)
            monkeypatch.setattr(authority, "_clock", ledger._clock)
        await await_until(
            read_sent.is_set,
            timeout=5,
            description="the earlier PTT read to reach the wire",
        )
        read_sent.clear()
    assert (await client.command("unkey", "ptt_off")).get("ok") is True
    await await_until(
        off_sent.is_set,
        timeout=5,
        description="the ptt_off frame to reach the wire",
    )
    # The simulator drops the ptt_off ACK, so actuate waits out the full
    # _civ_get_timeout on the loop before the release readback (or the
    # not-quiescent outcome while A is still owed). Nothing downstream --
    # no B dispatch, no settlement -- can happen before that deadline, so
    # drive it now, before awaiting anything that depends on it.
    await virtual_clock.elapse(stack.radio._civ_get_timeout + 0.1)
    if case == "earlier-late-read":
        # A's answer arrives now, behind the newer ``ptt_off`` on the wire.
        script["case"] = None
        assert len(script["held"]) == 1
        for reply in script["held"]:
            await runtime._route_civ_frame(
                parse_civ_frame(reply), generation=stack.radio._civ_epoch
            )
        assert a.answered_by is not None
        # The first release already settled UNCERTAIN without a readback
        # (A was owed, so the ledger was not quiescent). The readback
        # needs an explicitly driven retry: the scheduler's own wait is
        # parked on the frozen loop.
        authority._retry_due = authority._clock()
        retry = asyncio.ensure_future(authority._process_due())
        await virtual_clock.elapse(stack.radio._civ_get_timeout + 0.1)
        await await_until(
            retry.done,
            timeout=5,
            description="the late-A release retry to settle",
        )
        await retry
    if case == "key-during-confirmation":
        await await_until(
            read_sent.is_set,
            timeout=5,
            description="the release readback to reach the wire",
        )
        b = script["b"]
        assert b is not None and b.answered_by is None
        held_key = asyncio.ensure_future(client.command("held", "ptt_on"))
        await await_until(
            held_key.done,
            timeout=5,
            description="the key during confirmation to be refused",
        )
        response = held_key.result()
        assert response.get("ok") is False
        assert authority.snapshot_nowait().state.release_required
        frame = parse_civ_frame(
            build_civ_frame(
                CONTROLLER_ADDR, stack.radio._radio_addr, 0x1C, sub=0, data=b"\x00"
            )
        )
        await runtime._route_civ_frame(frame, generation=stack.radio._civ_epoch)
        assert b.answered_by is frame
        script["case"] = None
        for reply in script["held"]:
            await runtime._route_civ_frame(
                parse_civ_frame(reply), generation=stack.radio._civ_epoch
            )
    if case in ("clean-rx", "key-during-confirmation", "earlier-late-read"):
        # The verified release readback settles in read_transmit_state, which
        # yields the loop for _PTT_READBACK_SETTLE_S after a False readback.
        # On the virtual loop that timer only fires via elapse; the readback
        # is already answered here (by the simulator, or by the forged frame
        # above), so one small elapse releases exactly that settle and
        # nothing else. The silent case never dispatches a readback (the
        # ledger is not quiescent while A is owed), so it needs none.
        await await_until(
            lambda: script.get("b") is not None and script["b"].answered_by is not None,
            timeout=5,
            description="the release readback to be answered",
        )
        await virtual_clock.elapse(0.01)
    assert stack.sim.ptt_on is False
    if case == "earlier-silent-read":
        await await_until(
            lambda: not authority.snapshot_nowait().state.pending_effect,
            timeout=5,
            description="the unverifiable release attempt to settle",
        )
        assert authority.snapshot_nowait().state.release_required
        assert not await client.key("blocked")
        assert authority._retry_due is not None
        authority._retry_due = authority._clock()
        off_sent.clear()
        # The retry's ptt_off ACK is dropped too, so awaiting the retry
        # directly would park on the frozen loop: run it while driving
        # its ACK deadline.
        retry = asyncio.ensure_future(authority._process_due())
        await virtual_clock.elapse(stack.radio._civ_get_timeout + 0.1)
        await await_until(
            retry.done,
            timeout=5,
            description="the release retry to settle",
        )
        await retry
        assert off_sent.is_set()
        assert authority.snapshot_nowait().state.release_required
        assert not await client.key("blocked-after-retry")
        assert any(entry is a for entry in ledger._owed) and a.answered_by is None
        assert script["b"] is None
    else:
        # Same predicate _wait_released used: Core holds and owes no TX.
        def _released() -> bool:
            state = authority.snapshot_nowait().state
            return (
                state.intent.kind is ManagedTxIntentKind.RX
                and not state.release_required
            )

        await await_until(
            _released,
            timeout=_RELEASE_DEBT_GRACE_S,
            description="the release debt to clear",
        )
        script["armed"] = False
        assert await client.key("next")
        await await_until(
            lambda: stack.sim.ptt_on is True,
            timeout=1,
            description="the simulator to report keyed again",
        )
    # Disarm before teardown in every case: teardown writes must get real
    # ACKs instead of parking on the frozen ACK deadline.
    script["armed"] = False
    assert [on for _, on in stack.sim.ptt_set_writes].count(True) == (
        1 if case == "earlier-silent-read" else 2
    )
    assert any(not on for _, on in stack.sim.ptt_set_writes)

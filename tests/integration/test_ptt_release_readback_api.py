from __future__ import annotations

import asyncio
from collections import deque

import pytest
from integration.test_tx_under_fault_matrix import (
    _FrozenClock,
    _WsKeyClient,
    _http_json,
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
    _wait_released,
)

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.runtime import radio as radio_module
from rigplane.runtime._civ_rx import _PttReadContext
from rigplane.runtime.managed_tx_state import ActuationOperation, ActuationResult
from rigplane.runtime.radio import CoreRadio
from rigplane.testing.timing import await_until

pytestmark = pytest.mark.mock_integration


@pytest.fixture
async def api(tmp_path, monkeypatch):
    stack = await _stand_up_stack(
        tmp_path, loss="hold", tot_seconds=30, unsolicited=False
    )
    client = None
    try:
        await _wait_ptt_observed(stack.web, 20)
        stack.web._controller._clock = _FrozenClock()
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
            "a_held": 0,
        }
        read_sent, off_sent = asyncio.Event(), asyncio.Event()
        runtime, pending = stack.radio._civ_runtime, deque()
        async with asyncio.timeout(5):
            while not runtime._ptt_reply_ledger.eligible():
                await asyncio.sleep(0)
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
            if script["case"] == "delayed-write-fb":
                if cmd == 0x0F and payload == b"\x01":
                    script["late_fb"] = response
                    script["write_answer_held"].set()
                    return None
                if cmd == 0x1C and payload == b"\x00\x00":
                    off_sent.set()
                    return script.pop("late_fb", None)
                if cmd == 0x1C and payload == b"\x00" and script["b"] is not None:
                    if isinstance(owner, _PttReadContext):
                        script["readback"] = response
                        read_sent.set()
                    else:
                        script["held"].append(response)
                    return None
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
                            # MOR-5246: every non-readback reply stays
                            # withheld so late delivery keeps receipt order,
                            # but only read A counts toward the delivery
                            # assertion below. The release's own
                            # authoritative confirmation read
                            # (TxSafetySupervisor READ_PTT via
                            # ManagedRadioRuntime._host_read, recorded with
                            # owner None) can land here too on a slow loop.
                            # A real IC-7610 / IC-7300 session sends it the
                            # same way through the shared Icom backend, so it
                            # is legitimate traffic, not a duplicate from the
                            # release path.
                            script["held"].append(response)
                            if owner is script["a_owner"]:
                                script["a_held"] += 1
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
async def test_release_readback_through_http_and_websocket(api, case, monkeypatch):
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
    await _wait_ptt(stack.sim, True, 1)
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
        await asyncio.wait_for(read_sent.wait(), 1)
        read_sent.clear()
    assert (await client.command("unkey", "ptt_off")).get("ok") is True
    await asyncio.wait_for(off_sent.wait(), 1)
    if case == "earlier-late-read":
        # A's answer arrives now, behind the newer ``ptt_off`` on the wire.
        script["case"] = None
        assert script["a_held"] == 1
        for reply in script["held"]:
            await runtime._route_civ_frame(
                parse_civ_frame(reply), generation=stack.radio._civ_epoch
            )
        assert a.answered_by is not None
    if case == "key-during-confirmation":
        await asyncio.wait_for(read_sent.wait(), 5)
        b = script["b"]
        assert b is not None and b.answered_by is None
        response = await asyncio.wait_for(client.command("held", "ptt_on"), 0.2)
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
    assert stack.sim.ptt_on is False
    if case == "earlier-silent-read":
        async with asyncio.timeout(1):
            while authority.snapshot_nowait().state.pending_effect:
                await asyncio.sleep(0)
        assert authority.snapshot_nowait().state.release_required
        assert not await client.key("blocked")
        assert authority._retry_due is not None
        authority._retry_due = authority._clock()
        off_sent.clear()
        await authority._process_due()
        assert off_sent.is_set()
        assert authority.snapshot_nowait().state.release_required
        assert not await client.key("blocked-after-retry")
        assert any(entry is a for entry in ledger._owed) and a.answered_by is None
        assert script["b"] is None
    else:
        await _wait_released(stack.composition)
        script["armed"] = False
        assert await client.key("next")
        await _wait_ptt(stack.sim, True, 1)
    assert [on for _, on in stack.sim.ptt_set_writes].count(True) == (
        1 if case == "earlier-silent-read" else 2
    )
    assert any(not on for _, on in stack.sim.ptt_set_writes)


async def test_delayed_write_fb_cannot_clear_release_before_rx_readback(
    api, monkeypatch
):
    stack, client, script, read_sent, off_sent = api
    radio, authority = stack.radio, stack.composition.authority
    runtime, tracker = radio._civ_runtime, radio._civ_request_tracker
    assert await client.key("first")
    await _wait_ptt(stack.sim, True, 1)
    script["case"] = "delayed-write-fb"
    write_answer_held = script["write_answer_held"] = asyncio.Event()
    await runtime.execute_civ_transaction(
        build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x0F, data=b"\x01"),
        expect="none",
    )
    await await_until(
        write_answer_held.is_set,
        timeout=1,
        description="the held late FB of the no-wait write",
    )
    assert parse_civ_frame(script["late_fb"]).command == 0xFB
    stamp = tracker.ack_unclaimed_at
    assert stamp is not None
    # Model delivery after the ambiguity window without delaying the real API.
    aged_stamp = stamp - 2 * radio._civ_get_timeout
    monkeypatch.setattr(tracker, "_ack_unclaimed_at", aged_stamp)

    def wake_on_release_settlement():
        last = authority.snapshot_nowait().state.last_actuation
        if last is not None and last.operation is ActuationOperation.FORCE_RECEIVE:
            read_sent.set()

    unsubscribe = authority.subscribe_changes(wake_on_release_settlement)
    try:
        assert (await client.command("unkey", "ptt_off")).get("ok") is True
        await await_until(
            off_sent.is_set, timeout=1, description="the unkey frame on the wire"
        )
        # Wake on a held readback or an early settlement on the bare FB.
        await await_until(
            read_sent.is_set,
            timeout=1,
            description="the release readback or its settlement",
        )
        state = authority.snapshot_nowait().state
        assert state.release_required and state.pending_effect is not None
        assert tracker.ack_unclaimed_at == aged_stamp
        assert stack.sim.ptt_on is False

        readback = parse_civ_frame(script["readback"])
        assert readback.data == b"\x00"
        read_sent.clear()
        script["case"] = None
        await runtime._route_civ_frame(readback, generation=radio._civ_epoch)
        for reply in script["held"]:
            await runtime._route_civ_frame(
                parse_civ_frame(reply), generation=radio._civ_epoch
            )
        assert script["b"].answered_by is readback
        await await_until(
            read_sent.is_set,
            timeout=1,
            description="the release readback or its settlement",
        )
        state = authority.snapshot_nowait().state
        assert not state.release_required
        assert state.last_actuation.result is ActuationResult.ACCEPTED
    finally:
        unsubscribe()

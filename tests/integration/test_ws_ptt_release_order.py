"""PTT release and EOF bypass the same socket's awaited radio commands."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from rigplane.runtime.managed_tx_state import ManagedTxIntentKind, ManagedTxOutcome
from rigplane.web.handlers.control import ControlHandler
from rigplane.ws import WS_OP_CLOSE, WebSocketConnection, make_frame

sys.path.insert(0, str(Path(__file__).parent))

from rigplane_testkit.sim.serve import DEFAULT_KEEPALIVE_HOLD_S  # noqa: E402
from test_lost_reply_after_session_drop import _connect_lane_client  # noqa: E402
from test_tx_under_fault_matrix import (  # noqa: E402
    _GATE_TIMEOUT_S,
    _KEY_DEADLINE_S,
    _LINK_FAULT_TOT_S,
    _Stack,
    _WsKeyClient,
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
)

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(reason="WebSocket and UDP radio simulator"),
]

_SPLIT = {"freq_hz": 14_080_000, "selected": False}
_SPLIT_MODE = {"mode": 1, "selected": False, "data": False, "filter_width": 2}
_ANT = {"on": True}


@pytest.fixture
async def simulated_stack(tmp_path: Path) -> AsyncIterator[_Stack]:
    # No test here is about losing the link, but the stand-up's short timers give
    # it up when the runner is quiet for a couple of seconds, and the reconnect
    # then refuses the commands under test (MOR-7128): run on the recorded
    # session hold and the production idle watchdog.
    stack = await _stand_up_stack(
        tmp_path,
        loss="release",
        tot_seconds=_LINK_FAULT_TOT_S,
        unsolicited=False,
        sim_options={"keepalive_hold_s": DEFAULT_KEEPALIVE_HOLD_S},
    )
    stack.radio._watchdog_timeout = 30.0
    try:
        yield stack
    finally:
        await _tear_down_stack(stack)


@pytest.fixture
async def station(
    simulated_stack: _Stack,
) -> AsyncIterator[tuple[_Stack, _WsKeyClient]]:
    client = await _connect_lane_client(simulated_stack, "ws")
    assert isinstance(client, _WsKeyClient)
    try:
        await _wait_ptt_observed(simulated_stack.web, _GATE_TIMEOUT_S)
        yield simulated_stack, client
    finally:
        await client.close()


async def _send(
    client: _WsKeyClient,
    command_id: str,
    name: str,
    params: dict[str, Any] | None = None,
) -> None:
    await client.send(
        {"type": "cmd", "id": command_id, "name": name, "params": params or {}}
    )


async def _reply(
    client: _WsKeyClient,
    command_id: str,
    *,
    ok: bool | None = True,
    code: str = "other",
    superseded: bool = False,
    result: dict[str, Any] | None = None,
) -> None:
    response = await client._until(lambda msg: msg.get("type") == "response")  # noqa: SLF001
    assert response["id"] == command_id, response
    if ok is not None:
        assert response["ok"] is ok, response
    if ok is False:
        assert response["error"] == "radio_nak"
        assert response["code"] == code
    if superseded:
        assert response["result"] == {"superseded": True}
    if result is not None:
        assert response["result"] == result


async def _hold_poller(stack: _Stack, patch: pytest.MonkeyPatch) -> asyncio.Event:
    gate, entered = asyncio.Event(), asyncio.Event()
    poller = stack.web._radio_poller  # noqa: SLF001
    send_query = poller._send_query  # noqa: SLF001

    async def held_query() -> None:
        entered.set()
        await gate.wait()
        await send_query()

    patch.setattr(poller, "_send_query", held_query)
    try:
        await asyncio.wait_for(entered.wait(), _KEY_DEADLINE_S)
    except BaseException:
        gate.set()
        raise
    return gate


class _Submissions:
    """Observe insertion and completion of the real poller entries."""

    def __init__(self, stack: _Stack, patch: pytest.MonkeyPatch) -> None:
        self.entries: asyncio.Queue[tuple[str | None, asyncio.Future[Any]]] = (
            asyncio.Queue()
        )
        queue_type = type(stack.web.command_queue)
        put_ordered = queue_type.put_ordered

        def capture(queue: Any, command: Any, **kwargs: Any) -> Any:
            entry = put_ordered(queue, command, **kwargs)
            if queue is stack.web.command_queue and entry.future is not None:
                self.entries.put_nowait((entry.command_id, entry.future))
            return entry

        patch.setattr(queue_type, "put_ordered", capture)

    async def next(self, command_id: str | None) -> asyncio.Future[Any]:
        observed_id, completion = await asyncio.wait_for(
            self.entries.get(), _KEY_DEADLINE_S
        )
        assert observed_id == command_id
        return completion


def _observe_disconnect(stack: _Stack, patch: pytest.MonkeyPatch) -> asyncio.Event:
    started = asyncio.Event()
    authority = stack.composition.authority

    def observe(name: str) -> None:
        end = getattr(authority, name)

        def capture(target: Any) -> Any:
            started.set()
            return end(target)

        patch.setattr(authority, name, capture)

    observe("close_channel")
    observe("start_owner_disconnect")
    return started


def _observe_unregister(stack: _Stack, patch: pytest.MonkeyPatch) -> asyncio.Event:
    unregistered = asyncio.Event()
    unregister = stack.web.unregister_control_event_queue

    def capture(*args: Any, **kwargs: Any) -> None:
        unregister(*args, **kwargs)
        unregistered.set()

    patch.setattr(stack.web, "unregister_control_event_queue", capture)
    return unregistered


@pytest.mark.parametrize("ahead", [False, True], ids=["at-authority", "behind-set"])
@pytest.mark.parametrize("end", ["ptt_off", "ptt", "close"])
async def test_pending_press_never_keys(
    station: tuple[_Stack, _WsKeyClient],
    monkeypatch: pytest.MonkeyPatch,
    ahead: bool,
    end: str,
) -> None:
    stack, client = station
    submitted = _Submissions(stack, monkeypatch)
    disconnect = _observe_disconnect(stack, monkeypatch)
    unregistered = _observe_unregister(stack, monkeypatch)
    gate = await _hold_poller(stack, monkeypatch)
    start = len(stack.sim.ptt_set_writes)
    try:
        if ahead:
            await _send(client, "set", "set_civ_output_ant", _ANT)
        await _send(client, "press", "ptt_on")
        completion = await submitted.next("set" if ahead else None)
        if end == "close":
            await client.close()
            await asyncio.wait_for(disconnect.wait(), _KEY_DEADLINE_S)
        else:
            await _send(
                client, "release", end, {"state": False} if end == "ptt" else {}
            )
            # Both releases read while the press is pending get the normal
            # release reply when their authority receipts show RX.
            result = {"state": False} if end == "ptt" else {}
            await _reply(client, "release", result=result)
            await _send(client, "release-again", end, result)
            await _reply(client, "release-again", result=result)

        assert not completion.done()
        gate.set()
        if end == "close":
            await asyncio.wait_for(unregistered.wait(), _KEY_DEADLINE_S)
            if ahead:
                assert completion.done() and not completion.cancelled()
                assert submitted.entries.empty()
        else:
            if ahead:
                await _reply(client, "set", ok=None)
            await _reply(client, "press", superseded=True)
            await _send(client, "barrier", "set_split_freq", _SPLIT)
            await _reply(client, "barrier")
        assert not any(on for _, on in stack.sim.ptt_set_writes[start:])
    finally:
        gate.set()


@pytest.mark.parametrize(
    ("name", "params"), [("set_split_freq", _SPLIT), ("set_civ_output_ant", _ANT)]
)
@pytest.mark.parametrize("close", [False, True], ids=["release", "close"])
async def test_keyed_release_bypasses_held_set(
    station: tuple[_Stack, _WsKeyClient],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    params: dict[str, Any],
    close: bool,
) -> None:
    stack, client = station
    assert await client.key("key")
    await _wait_ptt(stack.sim, True, _KEY_DEADLINE_S)
    submitted = _Submissions(stack, monkeypatch)
    gate = await _hold_poller(stack, monkeypatch)
    start = len(stack.sim.ptt_set_writes)
    try:
        await _send(client, "set", name, params)
        completion = await submitted.next("set")
        if close:
            await client.close()
        else:
            await _send(client, "release", "ptt_off")
            await _reply(client, "release")
        await _wait_ptt(stack.sim, False, _KEY_DEADLINE_S)
        assert any(not on for _, on in stack.sim.ptt_set_writes[start:])
        assert not completion.done()
        gate.set()
        if not close:
            await _reply(client, "set", ok=True if name == "set_split_freq" else None)
        elif name == "set_split_freq":
            await asyncio.wait_for(asyncio.shield(completion), _KEY_DEADLINE_S)
        else:
            done, _ = await asyncio.wait((completion,), timeout=_KEY_DEADLINE_S)
            assert completion in done and not completion.cancelled()
    finally:
        gate.set()


async def test_press_release_press_keeps_only_the_new_press(
    station: tuple[_Stack, _WsKeyClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, client = station
    submitted = _Submissions(stack, monkeypatch)
    gate = await _hold_poller(stack, monkeypatch)
    start = len(stack.sim.ptt_set_writes)
    try:
        await _send(client, "first", "ptt_on")
        await submitted.next(None)
        await _send(client, "release", "ptt_off")
        await _send(client, "second", "ptt", {"state": True})
        # The release ACKs in RX while the first press is still pending.
        await _reply(client, "release", result={})
        assert not stack.sim.ptt_on
        gate.set()
        await _reply(client, "first", superseded=True)
        await _reply(client, "second")
        assert stack.sim.ptt_on
        assert [on for _, on in stack.sim.ptt_set_writes[start:] if on] == [True]
        assert (await client.command("held", "set_split_freq", _SPLIT))["ok"]
        assert stack.sim.ptt_on
        assert (await client.command("up", "ptt_off"))["ok"]
        await _wait_ptt(stack.sim, False, _KEY_DEADLINE_S)
    finally:
        gate.set()


@pytest.mark.parametrize("name", ["ptt_off", "ptt"])
async def test_release_without_a_press_is_a_no_op(
    station: tuple[_Stack, _WsKeyClient], name: str
) -> None:
    """MOR-6828: a release with nothing keyed is taken, and nothing is written."""
    stack, client = station
    start = len(stack.sim.ptt_set_writes)
    await _send(client, "release", name, {"state": False} if name == "ptt" else {})
    await _reply(client, "release", result={"state": False} if name == "ptt" else {})
    assert stack.sim.ptt_set_writes[start:] == []


async def test_release_with_pending_press_still_refused_during_latched_transmit(
    station: tuple[_Stack, _WsKeyClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, client = station
    authority = stack.composition.authority
    try:
        assert await authority.transmit_on() is ManagedTxOutcome.ACCEPTED
        await _wait_ptt(stack.sim, True, _KEY_DEADLINE_S)
        snapshot = await authority.snapshot()
        assert snapshot.state.intent.kind is ManagedTxIntentKind.TRANSMIT
        submitted = _Submissions(stack, monkeypatch)
        gate = await _hold_poller(stack, monkeypatch)
        try:
            # The FIFO keeps the press pending while the release reaches authority.
            await _send(client, "set", "set_split_freq", _SPLIT)
            completion = await submitted.next("set")
            await _send(client, "press", "ptt", {"state": True})
            await _send(client, "release", "ptt_off")
            await _reply(client, "release", ok=False)
            assert not completion.done()
            assert stack.sim.ptt_on
            gate.set()
            await _reply(client, "set", ok=None)
            await _reply(client, "press", ok=None)
        finally:
            gate.set()
    finally:
        await authority.force_off()


async def test_release_after_a_failed_press_is_a_no_op(
    station: tuple[_Stack, _WsKeyClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, client = station
    start = len(stack.sim.ptt_set_writes)

    def fail_before_submission() -> int:
        raise RuntimeError("test queue failure")

    with monkeypatch.context() as patch:
        patch.setattr(
            stack.web.command_queue,
            "capture_connection_generation",
            fail_before_submission,
        )
        await _send(client, "press", "ptt_on")
        await _reply(client, "press", ok=False, code="authority_unavailable")

    await _send(client, "release", "ptt_off")
    await _reply(client, "release", result={})
    assert stack.sim.ptt_set_writes[start:] == []


async def test_healthy_press_stays_keyed_until_release(
    station: tuple[_Stack, _WsKeyClient],
) -> None:
    stack, client = station
    start = len(stack.sim.ptt_set_writes)
    await _send(client, "press", "ptt", {"state": True})
    await _reply(client, "press")
    await _wait_ptt(stack.sim, True, _KEY_DEADLINE_S)
    await _send(client, "held", "set_split_freq", _SPLIT)
    await _reply(client, "held")
    assert [on for _, on in stack.sim.ptt_set_writes[start:]] == [True]
    await _send(client, "release", "ptt", {"state": False})
    await _reply(client, "release")
    await _wait_ptt(stack.sim, False, _KEY_DEADLINE_S)


@pytest.mark.parametrize("ahead", [False, True], ids=["at-authority", "behind-set"])
async def test_overtaken_press_still_refused_while_another_owner_holds(
    station: tuple[_Stack, _WsKeyClient], monkeypatch: pytest.MonkeyPatch, ahead: bool
) -> None:
    stack, holder = station
    assert await holder.key("holder")
    await _wait_ptt(stack.sim, True, _KEY_DEADLINE_S)
    client = await _connect_lane_client(stack, "ws")
    assert isinstance(client, _WsKeyClient)
    submitted = _Submissions(stack, monkeypatch)
    try:
        gate = await _hold_poller(stack, monkeypatch)
        start = len(stack.sim.ptt_set_writes)
        try:
            if ahead:
                await _send(client, "set", "set_split_freq", _SPLIT)
            await _send(client, "press", "ptt_on")
            completion = await submitted.next("set" if ahead else None)
            await _send(client, "release", "ptt_off")
            await _reply(client, "release", ok=False, code="tx_held_by_other")
            assert not completion.done()
            gate.set()
            if ahead:
                await _reply(client, "set")
            await _reply(client, "press", ok=False, code="tx_held_by_other")
            assert stack.sim.ptt_on
            assert stack.sim.ptt_set_writes[start:] == []
        finally:
            gate.set()
    finally:
        await client.close()
    assert (await holder.command("holder-release", "ptt_off"))["ok"]
    await _wait_ptt(stack.sim, False, _KEY_DEADLINE_S)


def _observe_set_writes(stack: _Stack, patch: pytest.MonkeyPatch) -> list[int]:
    sim = stack.sim
    dispatch = sim._dispatch_civ  # noqa: SLF001
    writes: list[int] = []

    def capture(cmd: int, payload: bytes, sender: int) -> bytes | None:
        if (cmd == 0x25 and len(payload) == 6) or (cmd == 0x26 and len(payload) == 4):
            writes.append(cmd)
        return dispatch(cmd, payload, sender)

    patch.setattr(sim, "_dispatch_civ", capture)
    return writes


def _fail_reply(command_id: str, patch: pytest.MonkeyPatch) -> asyncio.Event:
    failed = asyncio.Event()
    send_text = WebSocketConnection.send_text

    async def send(ws: WebSocketConnection, text: str) -> None:
        if json.loads(text).get("id") == command_id:
            failed.set()
            raise BrokenPipeError("reply write failed with reader still open")
        await send_text(ws, text)

    patch.setattr(WebSocketConnection, "send_text", send)
    return failed


async def test_failed_release_reply_drains_received_commands(
    station: tuple[_Stack, _WsKeyClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, client = station
    assert await client.key("initial-key")
    await _wait_ptt(stack.sim, True, _KEY_DEADLINE_S)
    failed = _fail_reply("release", monkeypatch)
    unregistered = _observe_unregister(stack, monkeypatch)
    writes = _observe_set_writes(stack, monkeypatch)
    submitted = _Submissions(stack, monkeypatch)
    gate = await _hold_poller(stack, monkeypatch)
    start = len(stack.sim.ptt_set_writes)
    try:
        await _send(client, "split", "set_split_freq", _SPLIT)
        completion = await submitted.next("split")
        await _send(client, "press", "ptt_on")
        await _send(client, "mode", "set_split_mode", _SPLIT_MODE)
        await _send(client, "release", "ptt_off")
        await asyncio.wait_for(failed.wait(), _KEY_DEADLINE_S)
        await _wait_ptt(stack.sim, False, _KEY_DEADLINE_S)
        assert not completion.done()
        gate.set()
        await asyncio.wait_for(unregistered.wait(), _KEY_DEADLINE_S)
        assert writes == [0x25, 0x26]
        assert not any(on for _, on in stack.sim.ptt_set_writes[start:])
    finally:
        gate.set()


async def test_failed_command_worker_reply_unkeys_and_ends_session(
    station: tuple[_Stack, _WsKeyClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, client = station
    failed = _fail_reply("press", monkeypatch)
    unregistered = _observe_unregister(stack, monkeypatch)
    start = len(stack.sim.ptt_set_writes)
    await _send(client, "press", "ptt_on")
    await asyncio.wait_for(failed.wait(), _KEY_DEADLINE_S)
    await asyncio.wait_for(unregistered.wait(), _KEY_DEADLINE_S)
    await _wait_ptt(stack.sim, False, _KEY_DEADLINE_S)
    assert [on for _, on in stack.sim.ptt_set_writes[start:]] == [True, False]


async def test_ordinary_commands_keep_wire_and_reply_order(
    station: tuple[_Stack, _WsKeyClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, client = station
    writes = _observe_set_writes(stack, monkeypatch)
    await _send(client, "split", "set_split_freq", _SPLIT)
    await _send(client, "mode", "set_split_mode", _SPLIT_MODE)
    await _reply(client, "split")
    await _reply(client, "mode")
    await _send(client, "barrier", "set_split_freq", _SPLIT)
    await _reply(client, "barrier")
    assert writes == [0x25, 0x26, 0x25]


async def _send_close(client: _WsKeyClient) -> None:
    writer = client._writer  # noqa: SLF001
    writer.write(make_frame(WS_OP_CLOSE, b"\x03\xe8", mask=True))
    await writer.drain()


async def test_immediate_close_drains_first_set(
    simulated_stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = simulated_stack
    writes = _observe_set_writes(stack, monkeypatch)
    disconnect = _observe_disconnect(stack, monkeypatch)
    unregistered = _observe_unregister(stack, monkeypatch)
    gate = asyncio.Event()
    run_commands = ControlHandler._run_commands  # noqa: SLF001

    async def held_worker(
        handler: ControlHandler, commands: asyncio.Queue[Any]
    ) -> None:
        await gate.wait()
        await run_commands(handler, commands)

    monkeypatch.setattr(ControlHandler, "_run_commands", held_worker)
    client = await _connect_lane_client(stack, "ws")
    assert isinstance(client, _WsKeyClient)
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _send(client, "split", "set_split_freq", _SPLIT)
        await _send_close(client)
        await asyncio.wait_for(disconnect.wait(), _KEY_DEADLINE_S)
        gate.set()
        await asyncio.wait_for(unregistered.wait(), _KEY_DEADLINE_S)
        assert writes == [0x25]
    finally:
        gate.set()
        await client.close()


@pytest.mark.parametrize("press", [False, True], ids=["two-sets", "press-between-sets"])
async def test_close_drains_sets_behind_held_queue(
    station: tuple[_Stack, _WsKeyClient], monkeypatch: pytest.MonkeyPatch, press: bool
) -> None:
    stack, client = station
    writes = _observe_set_writes(stack, monkeypatch)
    disconnect = _observe_disconnect(stack, monkeypatch)
    unregistered = _observe_unregister(stack, monkeypatch)
    submitted = _Submissions(stack, monkeypatch)
    gate = await _hold_poller(stack, monkeypatch)
    start = len(stack.sim.ptt_set_writes)
    try:
        await _send(client, "split", "set_split_freq", _SPLIT)
        completion = await submitted.next("split")
        if press:
            await _send(client, "press", "ptt_on")
        await _send(client, "mode", "set_split_mode", _SPLIT_MODE)
        await _send_close(client)
        await asyncio.wait_for(disconnect.wait(), _KEY_DEADLINE_S)
        assert not completion.done()
        gate.set()
        await asyncio.wait_for(unregistered.wait(), _KEY_DEADLINE_S)
        assert writes == [0x25, 0x26]
        assert not any(on for _, on in stack.sim.ptt_set_writes[start:])
    finally:
        gate.set()


async def test_release_bypasses_awaited_direct_read(
    station: tuple[_Stack, _WsKeyClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, client = station
    assert await client.key("key")
    await _wait_ptt(stack.sim, True, _KEY_DEADLINE_S)
    entered, gate = asyncio.Event(), asyncio.Event()

    async def held_read() -> int:
        entered.set()
        await gate.wait()
        return 0

    monkeypatch.setattr(stack.radio, "get_tuner_status", held_read)
    try:
        await _send(client, "read", "get_tuner_status")
        await asyncio.wait_for(entered.wait(), _KEY_DEADLINE_S)
        await _send(client, "release", "ptt_off")
        await _reply(client, "release")
        await _wait_ptt(stack.sim, False, _KEY_DEADLINE_S)
        gate.set()
        await _reply(client, "read")
    finally:
        gate.set()

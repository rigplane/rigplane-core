"""``memory_change`` from the control socket to the radio (MOR-6206).

The queue, the poller arm and the page around the operation that
``test_memory_change.py`` checks byte by byte. No radio is involved.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import test_memory_list_api as list_api
import test_memory_write_gate as write_gate
import test_radio_poller_tx_interlock as poller_tests
from rigplane.core.command_dispatch import CommandUnsupportedError
from rigplane.core.exceptions import CommandError
from rigplane.core.memory_change import (
    EMPTY_REVISION,
    MemoryChangeResult,
    MemoryClearSlot,
    MemoryCopyFrom,
    record_revision,
)
from rigplane.core.radio_protocol import MemoryChangeCapable
from rigplane.core.state_store import StateStore
from rigplane.radio import IcomRadio
from rigplane.runtime._poller_types import ChangeMemorySlot, CommandQueueEntry
from rigplane.web import server as web_server
from rigplane.web.radio_poller import CommandQueue, RadioPoller

_CLEAR = {"group": 1, "channel": 7, "expected": "ab", "action": "clear"}


@pytest.fixture
async def sent():
    """Send ``memory_change`` and take its queue entry, like the poller."""
    gate = write_gate.TestHandlerWriteGate()
    handler, queue = gate._handler("IC-705")
    tasks: list[asyncio.Task[Any]] = []

    async def send(params: dict[str, Any]) -> tuple[asyncio.Task[Any], Any]:
        task = asyncio.create_task(handler._enqueue_command("memory_change", params))
        tasks.append(task)
        for _ in range(1_000):
            if (entry := queue.take_entry()) is not None:
                return task, entry
            await asyncio.sleep(0)
        raise AssertionError("the command never reached the queue")

    yield send
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_the_answer_carries_how_the_change_ended(sent) -> None:
    source = {"group": 0, "channel": 3, "revision": "cd"}
    task, entry = await sent(
        {
            "group": 1,
            "channel": 7,
            "expected": EMPTY_REVISION,
            "action": "copy",
            "source": source,
        }
    )
    command = entry.command
    assert (command.group, command.channel, command.expected, command.change) == (
        1,
        7,
        EMPTY_REVISION,
        MemoryCopyFrom(0, 3, "cd"),
    )
    command.started.set()
    command.reply.set_result(MemoryChangeResult("done", revision="cd"))
    entry.future.set_result(None)
    answer = await task
    assert (answer["outcome"], answer["revision"]) == ("done", "cd")


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("started", "outcome"), [(False, "not_sent"), (True, "uncertain")]
)
async def test_a_change_that_breaks_off_says_whether_it_had_started(
    sent, started: bool, outcome: str
) -> None:
    task, entry = await sent(_CLEAR)
    if started:
        entry.command.started.set()
    entry.future.set_exception(CommandError("the link is gone"))
    answer = await task
    assert (answer["outcome"], answer["detail"]) == (outcome, "the link is gone")


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_change_stuck_in_the_queue_is_withdrawn(
    sent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_server, "_COMMAND_BATCH_STEP_TIMEOUT", 0)
    task, entry = await sent(_CLEAR)
    answer = await task
    assert (answer["outcome"], answer["reason"]) == ("not_sent", "interrupted")
    assert entry.future.cancelled()  # the poller skips it: it can no longer write


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "source", "error"),
    [
        (_CLEAR, "http", CommandUnsupportedError),
        (_CLEAR | {"channel": 100}, "websocket", ValueError),
        (_CLEAR | {"group": 100}, "websocket", ValueError),
        (
            _CLEAR
            | {
                "action": "copy",
                "source": {"group": 0, "channel": 100, "revision": "cd"},
            },
            "websocket",
            ValueError,
        ),
        (_CLEAR | {"extra": 1}, "websocket", ValueError),
    ],
)
async def test_a_bad_request_is_not_queued(
    params: dict[str, Any], source: Any, error: type[Exception]
) -> None:
    handler, queue = write_gate.TestHandlerWriteGate()._handler("IC-705")
    with pytest.raises(error):
        await handler._enqueue_command("memory_change", params, source=source)
    assert queue.drain() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_the_poller_runs_the_change_and_passes_on_lost_control(
    lost: bool,
) -> None:
    radio = poller_tests._memory_radio()
    result = MemoryChangeResult("done", revision=EMPTY_REVISION)
    radio.change_memory_slot = AsyncMock(return_value=result)
    store = StateStore()
    store.begin_provider_generation()
    poller = RadioPoller(radio, CommandQueue(), state_store=store)
    poller_tests._observe_ptt(store, False)
    reply = asyncio.get_running_loop().create_future()
    command = ChangeMemorySlot(1, 7, "ab", MemoryClearSlot(), reply)

    def currency() -> None:
        if command.started.is_set() and lost:
            raise CommandError("queued command session is no longer active")

    await poller._execute(command, validate_currency=currency)
    assert reply.result() is result and command.started.is_set()
    call = radio.change_memory_slot.await_args
    assert call.args == (1, 7, "ab", MemoryClearSlot())
    assert call.kwargs["is_current"]() is not lost


@pytest.mark.asyncio
async def test_a_change_waits_while_the_radio_transmits() -> None:
    radio = poller_tests._memory_radio()
    radio.change_memory_slot = AsyncMock()
    store = StateStore()
    store.begin_provider_generation()
    poller = RadioPoller(radio, CommandQueue(), state_store=store)
    poller_tests._observe_ptt(store, True)
    reply = asyncio.get_running_loop().create_future()
    entry = CommandQueueEntry(ChangeMemorySlot(1, 7, "ab", MemoryClearSlot(), reply))
    assert poller._stage_tx_interlocked_entries([entry]) == []
    radio.change_memory_slot.assert_not_awaited()


def _switched_on(radio: IcomRadio) -> IcomRadio:
    memory = replace(radio._profile.memory, record_changes_proven=True)
    radio._profile = replace(radio._profile, memory=memory)
    return radio


@pytest.mark.asyncio
async def test_a_page_offers_changes_only_when_the_profile_allows_them() -> None:
    radio = list_api._radio()
    assert isinstance(radio, MemoryChangeCapable)
    _status, off = await list_api._get(radio, "/api/v1/memories?start=3&count=2")
    assert "editable" not in off
    assert not any("revision" in entry for entry in off["entries"])

    _switched_on(radio)
    entries = await radio.read_memory_entries(0, [3, 4])
    record = list_api._IC705_GOLDEN[4:]
    assert [e.revision for e in entries] == [EMPTY_REVISION, record_revision(record)]

    _status, on = await list_api._get(radio, "/api/v1/memories?start=3&count=2")
    assert {"name", "frequency", "mode", "tone"} <= set(on["editable"])
    assert "split" not in on["editable"]
    assert [entry["revision"] for entry in on["entries"]] == [
        e.revision for e in entries
    ]

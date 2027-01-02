"""MOR-7267: what the page is told about a write its radio proves.

Real parts: the web server with its command service, the control handler, the
command queue and the poller's execution seat. The provider is a fake of the
``PhysicalWriteOutcomeCapable`` protocol that decides when and how each of its
writes ends; no CI-V is involved.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from rigplane.backends.rigctld_client.radio import RigctldClientRadio
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.capabilities import CAP_AGC, CAP_NB, CAP_NR
from rigplane.core.command_service import (
    COMMAND_OUTCOME_INVALIDATED,
    CommandExecutionResult,
    WriteOutcome,
    command_intent_from_request,
    observable_field_path,
)
from rigplane.core.exceptions import CommandError
from rigplane.core.radio_owned_modes import mode_write_correlation
from rigplane.core.radio_protocol import (
    PhysicalWriteDispatch,
    PhysicalWriteOutcomeCapable,
    PhysicalWriteReadbackResult,
    PhysicalWriteReadbackStatus,
    physical_write_outcome_commands,
)
from rigplane.core.state_pipeline_contracts import (
    CommandIntent,
    CommandLifecycleEvent,
    FieldPath,
)
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime._poller_types import CommandQueueEntry, PttOff
from rigplane.runtime.managed_tx_authority import (
    ManagedTxAuthority,
    ManagedTxSubmission,
)
from rigplane.runtime.managed_tx_state import (
    ActuationResult,
    ActuationSettled,
    ManagedTxState,
    PttDown,
    PttUp,
    reduce_managed_tx,
)
from rigplane.testing.timing import VirtualClock
from rigplane.web.handlers import ControlHandler
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer

pytestmark = [
    pytest.mark.timeout(60),
    pytest.mark.usefixtures("observed_rx_dispatch_premise"),
]

_TERMINAL = {"failed", "timed_out", "superseded", "reconciled"}


class _PlainRadio:
    """A dual-receiver radio that proves nothing."""

    model = "IC-7610"
    connected = True
    radio_ready = True
    managed_tx = None
    _civ_epoch = 1

    def __init__(self) -> None:
        self.profile = resolve_radio_profile(model=self.model)
        self.capabilities = {CAP_NB, CAP_NR, CAP_AGC}
        self.calls: list[tuple[Any, ...]] = []

    async def set_nb(self, on: bool, receiver: int = 0) -> None:
        self._written("operator_toggles", "nb", receiver, on)

    async def set_nr(self, on: bool, receiver: int = 0) -> None:
        self._written("operator_toggles", "nr", receiver, on)

    async def set_agc(self, mode: int, receiver: int = 0) -> None:
        self._written("operator_controls", "agc", receiver, mode)

    async def set_ptt(self, on: bool) -> None:
        self.calls.append(("ptt", on))

    def _written(self, family: str, name: str, receiver: int, value: Any) -> None:
        self.calls.append((name, receiver, value))


class _ProvingRadio(_PlainRadio):
    """A provider whose writes end when the test says so."""

    def __init__(
        self, commands: tuple[str, ...] = ("set_nr", "set_nb", "set_agc")
    ) -> None:
        super().__init__()
        self._commands = frozenset(commands)
        self._on_result: Callable[[PhysicalWriteReadbackResult], None] | None = None
        self._on_dispatch: Callable[[PhysicalWriteDispatch], None] | None = None
        #: The receiver whose field this provider reads, if not the written one.
        self.reads_receiver: int | None = None
        self.writes: list[PhysicalWriteDispatch] = []
        #: Command ids whose observation the server closed.
        self.closed: list[str] = []
        #: What a closed observation had proved.
        self.proved: PhysicalWriteReadbackStatus = "unverifiable"

    @property
    def physical_write_outcome_commands(self) -> frozenset[str]:
        return self._commands

    def set_physical_write_result_callback(
        self, callback: Callable[[PhysicalWriteReadbackResult], None] | None
    ) -> None:
        self._on_result = callback

    def set_physical_write_dispatch_callback(
        self, callback: Callable[[PhysicalWriteDispatch], None] | None
    ) -> None:
        self._on_dispatch = callback

    def _written(self, family: str, name: str, receiver: int, value: Any) -> None:
        super()._written(family, name, receiver, value)
        correlation = mode_write_correlation.get()
        if correlation is None or correlation.source is None:
            return
        assert self._on_dispatch is not None
        read = receiver if self.reads_receiver is None else self.reads_receiver

        def close() -> PhysicalWriteReadbackResult:
            self.closed.append(write.command_id)
            return self.result(write, self.proved)

        write = PhysicalWriteDispatch(
            command_id=correlation.command_id,
            source=correlation.source,
            session_id=correlation.session_id,
            path=observable_field_path(FieldPath.receiver(str(read), family, name)),
            close=close,
        )
        self.writes.append(write)
        self._on_dispatch(write)

    @staticmethod
    def result(
        write: PhysicalWriteDispatch, status: PhysicalWriteReadbackStatus
    ) -> PhysicalWriteReadbackResult:
        return PhysicalWriteReadbackResult(
            status=status,
            command_id=write.command_id,
            source=write.source,
            session_id=write.session_id,
            path=write.path,
            expected_value=True,
        )

    def settle(
        self, write: PhysicalWriteDispatch, status: PhysicalWriteReadbackStatus
    ) -> None:
        assert self._on_result is not None
        self._on_result(self.result(write, status))


class _Station:
    """One web server on one radio, and the page of session ``s1``."""

    def __init__(self, clock: VirtualClock, radio: _PlainRadio) -> None:
        self.clock = clock
        self.server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
        self.service = self.server.command_service
        self.poller = RadioPoller(
            radio,
            self.server.command_queue,
            state_store=self.server.command_state_store,
            clock=clock,
        )
        self.handler = ControlHandler(
            SimpleNamespace(outbound_progress=0),
            radio,
            "0.0.0-test",
            radio.model,
            server=self.server,
            clock=clock,
        )
        self.page: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.server._session_queues["s1"] = self.page

    async def click(
        self, command_id: str, name: str = "set_nb", receiver: int = 0, **params: Any
    ) -> None:
        """The page's command: accepted, acknowledged and waiting in the queue."""
        station = self

        class _Enqueue:
            async def execute(self, intent: CommandIntent) -> CommandExecutionResult:
                await station.handler._enqueue_legacy_command(
                    name,
                    dict(intent.params),
                    command_id=intent.id,
                    source=intent.source,
                    command_service=station.service,
                )
                return CommandExecutionResult()

        await self.service.execute(
            command_intent_from_request(
                name,
                {**(params or {"on": True}), "receiver": receiver},
                source="websocket",
                command_id=command_id,
                session_id="s1",
            ),
            executor=_Enqueue(),
        )

    def take(self) -> CommandQueueEntry:
        entry = self.server.command_queue.take_entry()
        assert entry is not None
        return entry

    async def run(self, entry: CommandQueueEntry | None = None) -> None:
        """One turn of the poll loop, for one queued command."""
        entry = self.take() if entry is None else entry
        try:
            await self.poller._execute_queued_entry(entry)
        except CommandError as exc:
            self.poller._mark_queued_command_failed(entry, exc)

    def ended(self, command_id: str) -> list[CommandLifecycleEvent]:
        return [
            event
            for event in self.service.lifecycle_events()
            if event.command_id == command_id and event.state in _TERMINAL
        ]

    def told(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """(lifecycle messages, notifications) the page got since the last call."""
        got = []
        while not self.page.empty():
            got.append(self.page.get_nowait())
        return (
            [message for message in got if message["type"] == "command_lifecycle"],
            [message for message in got if message["type"] == "notification"],
        )


async def _hello(radio: Any, *, served: bool = True) -> dict[str, Any]:
    sent: list[str] = []

    async def send_text(payload: str) -> None:
        sent.append(payload)

    handler = ControlHandler(
        SimpleNamespace(outbound_progress=0, send_text=send_text),
        radio,
        "0.0.0-test",
        radio.model,
        server=WebServer(radio, WebConfig(port=0)) if served else None,
    )
    await handler._send_hello()
    message: dict[str, Any] = json.loads(sent.pop())
    return message


def test_the_fake_provider_is_the_protocol() -> None:
    assert isinstance(_ProvingRadio(), PhysicalWriteOutcomeCapable)
    assert not isinstance(_PlainRadio(), PhysicalWriteOutcomeCapable)


@pytest.mark.parametrize("backend", [YaesuCatRadio, RigctldClientRadio])
def test_other_backends_advertise_nothing(backend: type) -> None:
    assert not hasattr(backend, "physical_write_outcome_commands")
    assert physical_write_outcome_commands(object.__new__(backend)) == frozenset()


async def test_hello_lists_what_the_radio_proves() -> None:
    hello = await _hello(_ProvingRadio())

    assert hello["commandOutcomes"] == ["set_agc", "set_nb", "set_nr"]


async def test_hello_is_otherwise_unchanged() -> None:
    plain = await _hello(_PlainRadio())

    assert list(plain) == [
        "type",
        "proto",
        "server",
        "version",
        "radio",
        "connected",
        "radio_ready",
        "capabilities",
    ]
    assert await _hello(_ProvingRadio(commands=())) == plain
    # Without a server nobody carries the evidence to the commands.
    assert "commandOutcomes" not in await _hello(_ProvingRadio(), served=False)


async def test_a_radio_that_proves_nothing_works_as_before(
    virtual_clock: VirtualClock,
) -> None:
    radio = _PlainRadio()
    station = _Station(virtual_clock, radio)
    await station.click("nb")
    entry = station.take()
    assert entry.expires_at_monotonic is None

    await virtual_clock.elapse(60.0)
    await station.run(entry)
    await virtual_clock.elapse(60.0)

    assert radio.calls == [("nb", 0, True)]
    assert station.ended("nb") == []
    assert station.told() == ([], [])


@pytest.mark.parametrize(
    ("status", "state", "outcome", "notified"),
    [
        ("mismatched", "failed", "not_applied", True),
        ("rejected", "failed", "refused", True),
        ("timed_out", "timed_out", "no_answer", True),
        ("unverifiable", "timed_out", "unverifiable", False),
        ("provider_lost", "failed", COMMAND_OUTCOME_INVALIDATED, True),
        ("superseded", "superseded", None, False),
    ],
)
@pytest.mark.parametrize(
    ("name", "params"),
    [("set_nb", {"on": True}), ("set_nr", {"on": True}), ("set_agc", {"mode": 3})],
)
async def test_an_outcome_reaches_its_own_command_once(
    virtual_clock: VirtualClock,
    status: PhysicalWriteReadbackStatus,
    state: str,
    outcome: str | None,
    notified: bool,
    name: str,
    params: dict[str, Any],
) -> None:
    radio = _ProvingRadio()
    station = _Station(virtual_clock, radio)
    for command_id, receiver in (("main", 0), ("sub", 1)):
        await station.click(command_id, name, receiver, **params)
        await station.run()
    assert station.told() == ([], [])

    radio.settle(radio.writes[1], status)
    # A second proof comes too late, whatever it says.
    radio.settle(radio.writes[1], "reconciled")
    radio.settle(radio.writes[1], "mismatched")

    [event] = station.ended("sub")
    assert event.state == state
    assert station.ended("main") == []
    [lifecycle], notices = station.told()
    details = {} if outcome is None else {"outcome": outcome}
    assert (lifecycle["commandId"], lifecycle["state"]) == ("sub", state)
    assert lifecycle["details"] == details
    assert len(notices) == notified
    if notified and status != "provider_lost":
        control = name.removeprefix("set_")
        write = WriteOutcome(outcome=outcome or "", control=control, receiver=1)
        assert WriteOutcome.from_event(event) == write
        assert notices[0]["code"] == "commandExecutionFailed"
        assert notices[0]["params"] == {"reason": event.message, **asdict(write)}

    # Its cap is gone with it; only the other command still waits for one.
    await virtual_clock.elapse(6.0)
    assert radio.closed == ["main"]
    assert len(station.ended("sub")) == 1


async def test_an_applied_write_is_reconciled_once(virtual_clock: VirtualClock) -> None:
    radio = _ProvingRadio()
    station = _Station(virtual_clock, radio)
    await station.click("nb")
    await station.run()

    radio.settle(radio.writes[0], "reconciled")
    radio.settle(radio.writes[0], "mismatched")

    [lifecycle], notices = station.told()
    assert (lifecycle["commandId"], lifecycle["state"]) == ("nb", "reconciled")
    assert set(lifecycle["details"]) == {"revision", "observationSeq"}
    assert notices == []
    assert len(station.ended("nb")) == 1


async def test_the_cap_runs_from_the_dispatch(virtual_clock: VirtualClock) -> None:
    radio = _ProvingRadio()
    radio.proved = "timed_out"
    station = _Station(virtual_clock, radio)
    await station.click("nb")
    await virtual_clock.elapse(3.0)
    await station.run()

    await virtual_clock.elapse(4.9)
    assert station.ended("nb") == []
    await virtual_clock.elapse(0.2)

    [event] = station.ended("nb")
    assert (event.state, (event.details or {})["outcome"]) == ("timed_out", "no_answer")
    assert radio.closed == ["nb"]


async def test_a_reading_of_the_other_receiver_proves_nothing(
    virtual_clock: VirtualClock,
) -> None:
    radio = _ProvingRadio()
    radio.reads_receiver = 0
    station = _Station(virtual_clock, radio)
    await station.click("nb", receiver=1)
    await station.run()

    [lifecycle], notices = station.told()
    assert lifecycle["details"] == {"outcome": "unverifiable"}
    assert notices == []
    assert radio.closed == ["nb"]


async def test_an_older_command_does_not_end_a_newer_one(
    virtual_clock: VirtualClock,
) -> None:
    radio = _ProvingRadio()
    station = _Station(virtual_clock, radio)
    for command_id in ("first", "second"):
        await station.click(command_id)
        await station.run()

    radio.settle(radio.writes[0], "superseded")

    assert [event.state for event in station.ended("first")] == ["superseded"]
    assert station.ended("second") == []
    radio.settle(radio.writes[1], "reconciled")
    assert [event.state for event in station.ended("second")] == ["reconciled"]


async def test_an_older_write_does_not_end_a_command_that_reuses_its_id(
    virtual_clock: VirtualClock,
) -> None:
    radio = _ProvingRadio()
    station = _Station(virtual_clock, radio)
    await station.click("same")
    await station.run()
    await station.click("same")
    assert radio.closed == ["same"]

    radio.settle(radio.writes[0], "mismatched")
    await virtual_clock.elapse(6.0)
    assert station.ended("same") == []

    await station.run()
    radio.settle(radio.writes[1], "reconciled")
    assert [event.state for event in station.ended("same")] == ["reconciled"]


@pytest.mark.parametrize("state", ["failed", "timed_out"])
async def test_an_unknown_outcome_is_not_sent(
    virtual_clock: VirtualClock, state: Any
) -> None:
    station = _Station(virtual_clock, _ProvingRadio())
    await station.click("nb")
    event = CommandLifecycleEvent(
        command_id="nb",
        state=state,
        timestamp_monotonic=virtual_clock(),
        source="websocket",
        target=FieldPath.receiver("0", "operator_toggles", "nb"),
        message="?",
        details={"session_id": "s1", "outcome": "perhaps"},
    )

    station.server._on_command_lifecycle_event(event)

    assert station.page.empty()


@pytest.mark.parametrize(("held", "sent"), [(9.9, True), (10.1, False)])
async def test_a_proved_command_waits_ten_seconds_to_go_out(
    virtual_clock: VirtualClock, held: float, sent: bool
) -> None:
    """10 s in the queue and 5 s of proof are the page's 15 s."""
    radio = _ProvingRadio()
    station = _Station(virtual_clock, radio)
    clicked = virtual_clock()
    await station.click("nb")
    entry = station.take()
    assert entry.expires_at_monotonic == clicked + 10.0

    await virtual_clock.elapse(held)
    await station.run(entry)
    await virtual_clock.elapse(6.0)

    assert radio.calls == ([("nb", 0, True)] if sent else [])
    [event] = station.ended("nb")
    assert event.state == ("timed_out" if sent else "failed")


async def test_only_proved_commands_expire(virtual_clock: VirtualClock) -> None:
    station = _Station(virtual_clock, _ProvingRadio(commands=("set_nb",)))

    await station.click("nr", "set_nr")

    assert station.take().expires_at_monotonic is None


async def test_ptt_is_neither_tracked_nor_delayed(virtual_clock: VirtualClock) -> None:
    """Press and release pass while a write still waits for its proof."""
    radio = _ProvingRadio()
    station = _Station(virtual_clock, radio)
    queue = station.server.command_queue
    await station.click("nb")
    await station.run()
    now = virtual_clock()

    press = reduce_managed_tx(ManagedTxState(), PttDown("s1", 1, "1", now, None))
    [effect] = press.effects

    async def settled() -> tuple[Any, ActuationSettled]:
        return press, ActuationSettled(
            token=effect.token,
            operation=effect.operation,
            result=ActuationResult.ACCEPTED,
        )

    ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def key() -> ManagedTxSubmission:
        await ready
        await radio.set_ptt(True)
        return ManagedTxSubmission(press, asyncio.create_task(settled()))

    pressed = asyncio.create_task(
        station.server.enqueue_managed_positive_tx(
            ready=ready,
            submission=asyncio.create_task(key()),
            source="websocket",
            session_id="s1",
            expires_at_monotonic=now + 3.0,
            connection_generation=radio._civ_epoch,
        )
    )
    await asyncio.sleep(0)
    entry = station.take()
    assert entry.expires_at_monotonic == now + 3.0
    await station.run(entry)
    await pressed
    queue.put(
        PttOff(),
        command_id="off",
        source="websocket",
        session_id="s1",
        command_service=station.service,
    )
    entry = station.take()
    assert entry.expires_at_monotonic is None
    await station.run(entry)

    assert radio.calls == [("nb", 0, True), ("ptt", True), ("ptt", False)]
    assert virtual_clock() == now
    assert [write.command_id for write in radio.writes] == ["nb"]
    assert station.ended("nb") == []
    assert station.told() == ([], [])
    radio.settle(radio.writes[0], "reconciled")
    assert [event.state for event in station.ended("nb")] == ["reconciled"]


@pytest.mark.parametrize(
    ("name", "params"), [("ptt_off", {}), ("ptt", {"state": False})]
)
async def test_an_unkey_goes_straight_to_the_authority(
    virtual_clock: VirtualClock, name: str, params: dict[str, Any]
) -> None:
    radio = _ProvingRadio()
    station = _Station(virtual_clock, radio)
    await station.click("waiting")
    now = virtual_clock()
    authority = Mock(spec=ManagedTxAuthority)
    transition = reduce_managed_tx(
        reduce_managed_tx(ManagedTxState(), PttDown("s1", 1, "1", now, None)).state,
        PttUp("s1", 1, "2"),
    )

    async def settled() -> tuple[Any, None]:
        return transition, None

    completion = asyncio.create_task(settled())
    authority.submit_ptt = AsyncMock(
        return_value=ManagedTxSubmission(transition, completion)
    )
    station.handler._managed_tx_authority = authority

    await station.handler._enqueue_managed_ptt(name, params, source="websocket")
    await completion

    authority.submit_ptt.assert_awaited_once_with(False, station.handler._tx_owner)
    assert virtual_clock() == now
    assert station.server.command_queue.pending_count == 1
    assert radio.writes == []

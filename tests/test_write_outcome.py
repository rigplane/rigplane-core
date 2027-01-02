"""MOR-7239: after NB, NR or AGC is set, the page learns what the radio did.

Real parts: the web server with its command service, the command queue, the
Icom poller's execution and read seats, the commander, the CI-V runtime and
its request tracker. Only the radio at the far end of the link is faked, and
everything that reads time runs on one virtual clock.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from importlib import import_module
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from _helpers import CIV_HEADER_SIZE, observe_selected_receiver
from rigplane.backends.ic705.serial import XieguSerialRadio
from rigplane.commander import Priority
from rigplane.commands import (
    CONTROLLER_ADDR,
    build_civ_frame,
    build_cmd29_frame,
    parse_civ_frame,
)
from rigplane.core import civ as civ_module
from rigplane.core.command_service import (
    CommandExecutionResult,
    command_intent_from_request,
)
from rigplane.core.exceptions import CommandError
from rigplane.core.exceptions import ConnectionError as RigplaneConnectionError
from rigplane.core.radio_protocol import physical_write_outcome_commands
from rigplane.core.state_pipeline_contracts import (
    CommandIntent,
    CommandLifecycleEvent,
    FieldPath,
)
from rigplane.radio import IcomRadio
from rigplane.runtime import _civ_rx
from rigplane.runtime.managed_tx_authority import ManagedTxAuthority
from rigplane.runtime.managed_tx_effect_lane import ManagedTxEffectLane
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.testing.timing import VirtualClock
from rigplane.types import CivFrame, bcd_encode
from rigplane.web.handlers import ControlHandler
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer
from test_managed_tx_authority import FakeConfigStore

pytestmark = pytest.mark.timeout(60)

_NB = 0x22
_AGC = 0x12
_TERMINAL = {"failed", "timed_out", "superseded", "reconciled"}


class _Rig:
    """The radio: it holds the 0x16 settings and answers in command order."""

    ordered_ingress = True
    my_id = 0x00010001
    remote_id = 0xDEADBEEF
    connected = True
    send_seq = 0
    rx_packet_count = 0

    def __init__(self, clock: VirtualClock) -> None:
        self.clock = clock
        self.radio: Any = None
        #: (sub-command, receiver) -> raw value.
        self.values: dict[tuple[int, int], int] = {}
        #: apply | refuse | silent | no_fb | fb_fa | fa_fb (applied, and another
        #: command's refusal comes along) | echo | echo_only (not applied)
        self.mode = "apply"
        self.modes: dict[tuple[int, int], str] = {}
        self.latency = 0.005
        self.apply_after = 0.0
        self.lose_answers = 0
        self.keyed = 0
        self.refuse_ptt_on = False
        #: The next write fails with it after its bytes left.
        self.failure: Exception | None = None
        #: Answers every question with this payload instead of the value.
        self.garble: bytes | None = None
        #: The next write returns to its sender only once this is set.
        self.drain: asyncio.Event | None = None
        self.sent: list[tuple[float, CivFrame]] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._last_arrival = 0.0

    async def send_tracked(
        self, data: bytes, *, is_current: Callable[[], bool] | None = None
    ) -> None:
        if is_current is not None and not is_current():
            raise CommandError("Tracked write is no longer current")
        frame = parse_civ_frame(bytes(data[CIV_HEADER_SIZE:]))
        self.sent.append((self.clock(), frame))
        self._answer(frame)
        if frame.data and self.failure is not None:
            failure, self.failure = self.failure, None
            raise failure
        drain = self.drain
        if frame.data and drain is not None:
            self.drain = None
            await drain.wait()

    def _answer(self, frame: CivFrame) -> None:
        key = (frame.sub or 0, frame.receiver or 0)
        mode = self.modes.get(key, self.mode)
        if (frame.command, frame.sub) == (0x1C, 0x00):
            if frame.data == b"\x01" and self.refuse_ptt_on:
                self.bare(0xFA)
            elif frame.data:
                self.keyed = frame.data[0]
                self.bare(0xFB)
            else:
                self.say(frame, bytes([self.keyed]))
            return
        if frame.command != 0x16 or mode == "silent":
            return
        if frame.data:
            self._write(key, mode, frame)
        elif self.lose_answers:
            self.lose_answers -= 1
        else:
            value = bytes([self.values.get(key, 0)])
            self.say(frame, value if self.garble is None else self.garble)

    def _write(self, key: tuple[int, int], mode: str, frame: CivFrame) -> None:
        if mode == "refuse":
            self.bare(0xFA)
            return
        if mode == "echo_only":
            self.say(frame, frame.data)
            return
        if self.apply_after:
            asyncio.get_running_loop().call_later(
                self.apply_after, self.values.__setitem__, key, frame.data[0]
            )
        else:
            self.values[key] = frame.data[0]
        if mode == "echo":
            self.say(frame, frame.data)
        for command in {"no_fb": (), "echo": (), "fa_fb": (0xFA, 0xFB)}.get(
            mode, (0xFB, 0xFA) if mode == "fb_fa" else (0xFB,)
        ):
            self.bare(command)

    def say(self, asked: CivFrame, data: bytes) -> None:
        address = self.radio._radio_addr
        if asked.receiver is None:
            raw = build_civ_frame(
                CONTROLLER_ADDR, address, asked.command, sub=asked.sub, data=data
            )
        else:
            raw = build_cmd29_frame(
                CONTROLLER_ADDR,
                address,
                asked.command,
                sub=asked.sub,
                data=data,
                receiver=asked.receiver,
            )
        self._deliver(raw, self.latency)

    def bare(self, command: int, delay: float | None = None) -> None:
        self._deliver(
            build_civ_frame(CONTROLLER_ADDR, self.radio._radio_addr, command),
            self.latency if delay is None else delay,
        )

    def _deliver(self, raw: bytes, delay: float) -> None:
        epoch = self.radio._civ_epoch
        runtime = self.radio._civ_runtime

        def arrive() -> None:
            task = asyncio.ensure_future(
                runtime._route_civ_frame(parse_civ_frame(raw), generation=epoch)
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        # A link keeps the order in which the radio answered. The loop keeps no
        # order between two calls due at one instant, so each is a bit later.
        self._last_arrival = max(self._last_arrival + 1e-4, self.clock() + delay)
        asyncio.get_running_loop().call_at(self._last_arrival, arrive)

    def questions(self, sub: int, receiver: int = 0) -> list[float]:
        return [
            at
            for at, frame in self.sent
            if (frame.command, frame.sub, frame.receiver or 0) == (0x16, sub, receiver)
            and not frame.data
        ]


class _Station:
    """One web server on one radio, and the page of session ``s1``."""

    def __init__(self, clock: VirtualClock, model: str) -> None:
        self.clock = clock
        self.rig = _Rig(clock)
        self.radio = IcomRadio("192.0.2.1", model=model, timeout=2.0)
        self.rig.radio = self.radio
        self.radio._civ_transport = self.rig  # type: ignore[assignment]
        self.radio._ctrl_transport = self.rig  # type: ignore[assignment]
        self.radio._connected = True
        self.real_interval = self.radio._civ_min_interval
        self.radio._civ_min_interval = 0.0
        if self.radio.profile.receiver_count > 1:
            observe_selected_receiver(self.radio, 0)
        self.server = WebServer(self.radio, WebConfig(host="127.0.0.1", port=0))
        self.poller = RadioPoller(
            self.radio,
            self.server.command_queue,
            state_store=self.server.command_state_store,
            clock=clock,
        )
        self.handler = ControlHandler(
            SimpleNamespace(outbound_progress=0),
            self.radio,
            "0.0.0-test",
            model,
            server=self.server,
            clock=clock,
        )
        self.page: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.server._session_queues["s1"] = self.page  # type: ignore[assignment]
        self.events: list[tuple[float, CommandLifecycleEvent]] = []
        self.server.command_service.subscribe_lifecycle(
            lambda event: self.events.append((clock(), event))
        )
        #: The poll loop stands still, as while another program owns the link.
        self.paused = False
        self._clicks = 0
        #: What a queued command raised.
        self.errors: list[Exception] = []

    async def work(self) -> None:
        """The poll loop: queued commands first, then the scheduler's reads."""
        scheduler = self.radio._acquisition_scheduler
        seen: set[str] = set()
        while True:
            while (entry := self.server.command_queue.take_entry()) is not None:
                try:
                    await self.poller._execute_queued_entry(entry)
                except Exception as exc:  # as the poll loop's ``execute_entry``
                    self.errors.append(exc)
                    self.poller._mark_queued_command_failed(entry, exc)
                await asyncio.sleep(0.012)
            for request in () if self.paused else scheduler.dispatchable_requests():
                if request.id in seen:
                    continue
                seen.add(request.id)
                result = await self.poller._acquisition_executor.execute(
                    request, already_sent_paths=frozenset()
                )
                scheduler.record_dispatch(
                    request.id, paths=result.sent_paths, now=self.clock()
                )
            await asyncio.sleep(0.025)

    async def click(self, name: str, receiver: int = 0, **params: Any) -> str:
        self._clicks += 1
        command_id = f"click-{self._clicks}"
        service, handler = self.server.command_service, self.handler

        class _Enqueue:
            async def execute(self, intent: CommandIntent) -> CommandExecutionResult:
                await handler._enqueue_legacy_command(
                    name,
                    dict(intent.params),
                    command_id=intent.id,
                    source=intent.source,
                    command_service=service,
                )
                return CommandExecutionResult()

        await service.execute(
            command_intent_from_request(
                name,
                {**params, "receiver": receiver},
                source="websocket",
                command_id=command_id,
                session_id="s1",
            ),
            executor=_Enqueue(),
        )
        return command_id

    def ended(self, command_id: str) -> list[tuple[float, CommandLifecycleEvent]]:
        return [
            (at, event)
            for at, event in self.events
            if event.command_id == command_id and event.state in _TERMINAL
        ]

    async def outcome(self, command_id: str) -> tuple[float, str, str | None]:
        """(seconds from the click, state, outcome) of its one terminal event."""
        await self.clock.elapse(10.0)
        [(at, event)] = self.ended(command_id)
        [clicked] = [
            when
            for when, item in self.events
            if item.command_id == command_id and item.state == "accepted"
        ]
        return at - clicked, event.state, (event.details or {}).get("outcome")

    def told(self, kind: str) -> list[dict[str, Any]]:
        """Messages of one kind the page got so far (read once per test)."""
        got = []
        while not self.page.empty():
            got.append(self.page.get_nowait())
        return [message for message in got if message["type"] == kind]


class _NoOutcomes:
    """The radio's outcome code switched off, as on a build without it."""

    commands: frozenset[str] = frozenset()

    def __getattr__(self, _hook: str) -> Callable[..., tuple[()]]:
        return lambda *_args: ()


@pytest.fixture
async def station_for(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Callable[..., _Station]]:
    class _ClockTime:
        monotonic = staticmethod(virtual_clock)

        def __getattr__(self, name: str) -> Any:
            return getattr(time, name)

    monkeypatch.setattr(civ_module, "time", _ClockTime())
    monkeypatch.setattr(_civ_rx, "time", _ClockTime())
    # Not ``rigplane.runtime.radio`` as an attribute: a legacy shim may hide it.
    monkeypatch.setattr(import_module("rigplane.runtime.radio"), "time", _ClockTime())
    running: list[tuple[_Station, asyncio.Task[None]]] = []

    def make(model: str = "IC-705") -> _Station:
        station = _Station(virtual_clock, model)
        station.radio._civ_runtime.start_worker()
        running.append((station, asyncio.ensure_future(station.work())))
        return station

    with patch.object(_civ_rx.CivRuntime, "start_pump"):
        yield make
        for station, work in running:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            await station.radio._civ_runtime.stop_worker()
            station.radio._civ_transport = None
            station.radio._connected = False


@pytest.mark.parametrize(
    ("name", "params"),
    [("set_nb", {"on": True}), ("set_nr", {"on": True}), ("set_agc", {"mode": 3})],
)
@pytest.mark.parametrize("mode", ["apply", "echo"])
async def test_an_applied_write_is_reconciled(
    station_for: Callable[..., _Station], name: str, params: dict[str, Any], mode: str
) -> None:
    station = station_for()
    station.rig.mode = mode
    command_id = await station.click(name, **params)

    after, state, _ = await station.outcome(command_id)

    assert (state, after < 0.5) == ("reconciled", True)
    [message] = station.told("command_lifecycle")
    assert message["commandId"] == command_id
    assert set(message["details"]) == {"revision", "observationSeq"}


async def test_a_refused_write_is_not_applied_by_the_ordinary_read_back(
    station_for: Callable[..., _Station],
) -> None:
    station = station_for()
    station.rig.mode = "refuse"
    command_id = await station.click("set_nb", on=True)

    after, state, outcome = await station.outcome(command_id)

    assert (state, outcome, after < 0.2) == ("failed", "not_applied", True)
    assert len(station.rig.sent) == 2
    messages = []
    while not station.page.empty():
        messages.append(station.page.get_nowait())
    [lifecycle] = [m for m in messages if m["type"] == "command_lifecycle"]
    assert (lifecycle["state"], lifecycle["details"]) == (
        "failed",
        {"outcome": "not_applied"},
    )
    [notice] = [m for m in messages if m["type"] == "notification"]
    assert notice["code"] == "commandExecutionFailed"
    assert notice["params"] == {
        "reason": "the radio did not apply the setting",
        "outcome": "not_applied",
        "control": "nb",
        "receiver": 0,
    }


async def test_silence_is_no_answer_at_the_cap(
    station_for: Callable[..., _Station],
) -> None:
    station = station_for()
    station.rig.mode = "silent"
    command_id = await station.click("set_agc", mode=1)

    after, state, outcome = await station.outcome(command_id)

    assert (state, outcome) == ("timed_out", "no_answer")
    assert 4.99 < after < 5.1
    [notice] = station.told("notification")
    assert notice["params"]["outcome"] == "no_answer"
    assert notice["params"]["control"] == "agc"


@pytest.mark.parametrize(
    ("old", "mode", "expected"),
    [
        (0, "apply", "reconciled"),
        (0, "refuse", "not_applied"),
        # The wanted value with no FB before it may be an echo of the write.
        (1, "refuse", "unverifiable"),
    ],
)
async def test_a_reading_asked_before_the_write_proves_nothing(
    station_for: Callable[..., _Station], old: int, mode: str, expected: str
) -> None:
    """Its answer, the old value, arrives after the write."""
    station = station_for()
    rig = station.rig
    rig.values[_NB, 0] = old
    rig.latency = 0.3
    await station.radio.send_civ(0x16, sub=_NB, wait_response=False)
    rig.latency = 0.005
    rig.values[_NB, 0] = 0
    rig.mode = mode

    _, state, outcome = await station.outcome(await station.click("set_nb", on=True))

    assert (outcome or state) == expected


@pytest.mark.parametrize(
    ("mode", "apply_after", "expected"),
    [
        ("apply", 0.0, "reconciled"),
        ("apply", 0.2, "unverifiable"),
        # The acknowledgement of this write is lost.
        ("no_fb", 0.2, "unverifiable"),
    ],
)
async def test_a_late_refusal_of_another_command_is_not_this_writes(
    station_for: Callable[..., _Station], mode: str, apply_after: float, expected: str
) -> None:
    station = station_for()
    station.rig.mode = mode
    station.rig.apply_after = apply_after
    await station.radio.send_civ(0x14, sub=0x02, data=b"\x01\x00", wait_response=False)
    station.rig.bare(0xFA, delay=0.04)

    _, state, outcome = await station.outcome(await station.click("set_nb", on=True))

    assert (outcome or state) == expected
    assert station.told("notification") == []


@pytest.mark.parametrize("mode", ["fa_fb", "fb_fa"])
@pytest.mark.parametrize(
    ("apply_after", "expected"), [(0.0, "reconciled"), (0.2, "unverifiable")]
)
async def test_a_refusal_beside_an_acknowledgement_is_ambiguous(
    station_for: Callable[..., _Station], mode: str, apply_after: float, expected: str
) -> None:
    station = station_for()
    station.rig.mode = mode
    station.rig.apply_after = apply_after

    _, state, outcome = await station.outcome(await station.click("set_nb", on=True))

    assert (outcome or state) == expected


async def test_a_refusal_without_a_reading_ends_nothing(
    station_for: Callable[..., _Station],
) -> None:
    """Another program owns the link: nothing is read."""
    station = station_for()
    station.rig.mode = "refuse"
    station.paused = True

    after, state, outcome = await station.outcome(
        await station.click("set_nb", on=True)
    )

    assert (state, outcome) == ("timed_out", "unverifiable")
    assert 4.99 < after < 5.1
    assert station.told("notification") == []


async def test_an_echo_of_a_write_is_not_the_answer_of_the_read(
    station_for: Callable[..., _Station],
) -> None:
    """It arrives after the read was sent, and the radio did not apply."""
    station = station_for()
    station.rig.mode = "echo_only"
    station.rig.latency = 0.1
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(0.08)
    assert station.rig.questions(_NB)

    _, state, outcome = await station.outcome(command_id)

    assert (state, outcome) == ("timed_out", "unverifiable")


async def test_the_late_echo_of_an_older_write_is_no_answer(
    station_for: Callable[..., _Station],
) -> None:
    """On, read, off, read; then both echoes and both answers, in order."""
    station = station_for()
    station.rig.mode = "echo"
    station.rig.latency = 0.9
    await station.click("set_nb", on=True)
    await station.clock.elapse(0.1)
    station.paused = True
    command_id = await station.click("set_nb", on=False)
    await station.clock.elapse(0.55)
    station.paused = False

    _, state, outcome = await station.outcome(command_id)

    assert (state, outcome) == ("reconciled", None)
    assert station.told("notification") == []


async def test_the_second_of_two_equal_echoes_is_no_answer(
    station_for: Callable[..., _Station],
) -> None:
    station = station_for()
    station.rig.mode = "echo_only"
    station.rig.latency = 0.3
    await station.click("set_nb", on=True)
    await station.clock.elapse(0.1)
    command_id = await station.click("set_nb", on=True)

    _, state, outcome = await station.outcome(command_id)

    assert (state, outcome) == ("timed_out", "unverifiable")


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("echo", "reconciled"),
        ("apply", "reconciled"),
        ("echo_only", "unverifiable"),
        ("no_fb", "unverifiable"),
    ],
)
async def test_a_refused_write_leaves_no_echo_to_wait_for(
    station_for: Callable[..., _Station], mode: str, expected: str
) -> None:
    """The operator clicks the same again after a refusal."""
    station = station_for()
    station.rig.mode = "refuse"
    _, _, first = await station.outcome(await station.click("set_nb", on=True))
    station.rig.mode = mode

    _, state, outcome = await station.outcome(await station.click("set_nb", on=True))

    assert (first, outcome or state) == ("not_applied", expected)


@pytest.mark.parametrize(
    ("asked_later", "expected"), [(False, "unverifiable"), (True, "reconciled")]
)
async def test_without_an_acknowledgement_the_first_equal_reading_may_be_an_echo(
    station_for: Callable[..., _Station], asked_later: bool, expected: str
) -> None:
    station = station_for()
    station.rig.mode = "no_fb"
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(1.0)
    assert station.ended(command_id) == []
    if asked_later:
        await station.radio.send_civ(0x16, sub=_NB, wait_response=False)

    _, state, outcome = await station.outcome(command_id)

    assert (outcome or state) == expected


@pytest.mark.parametrize(
    ("mode", "asked_later", "expected"),
    [
        ("apply", False, "no_answer"),
        ("refuse", False, "no_answer"),
        # Its reply pays the lost question, which was sent after the write too.
        ("apply", True, "reconciled"),
        ("refuse", True, "not_applied"),
    ],
)
async def test_after_a_lost_answer_any_later_reading_serves(
    station_for: Callable[..., _Station], mode: str, asked_later: bool, expected: str
) -> None:
    station = station_for()
    station.rig.mode = mode
    station.rig.lose_answers = 1
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(1.0)
    assert len(station.rig.questions(_NB)) == 1
    if asked_later:
        await station.radio.send_civ(0x16, sub=_NB, wait_response=False)

    _, state, outcome = await station.outcome(command_id)

    assert (outcome or state) == expected
    assert len(station.rig.questions(_NB)) == 1 + asked_later


async def test_a_slow_answer_from_before_the_pause_is_no_refusal(
    station_for: Callable[..., _Station],
) -> None:
    """It arrives after 0.5 s, and after a question that was sent later."""
    station = station_for()
    rig = station.rig
    rig.apply_after = 0.2
    rig.latency = 0.55
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(0.55)
    assert len(rig.questions(_NB)) == 1
    rig.latency = 0.005
    await station.radio.send_civ(0x16, sub=_NB, wait_response=False)

    assert (await station.outcome(command_id))[1] == "reconciled"


def _frames(station: _Station, since: float) -> list[tuple[Any, ...]]:
    return [
        (round(at - since, 4), frame.command, frame.sub, frame.data)
        for at, frame in station.rig.sent
    ]


@pytest.mark.parametrize("mode", ["apply", "refuse", "echo", "silent"])
@pytest.mark.parametrize("name", ["set_nb", "set_agc"])
async def test_a_click_sends_the_frames_it_sends_without_the_outcome_code(
    station_for: Callable[..., _Station], name: str, mode: str
) -> None:
    params = {"mode": 3} if name == "set_agc" else {"on": True}
    sent = []
    for watched in (True, False):
        station = station_for()
        station.radio._civ_min_interval = station.real_interval
        station.rig.mode = mode
        if not watched:
            station.radio._civ_runtime.write_outcomes = _NoOutcomes()  # type: ignore[assignment]
        clicked = station.clock()
        await station.click(name, **params)
        await station.clock.elapse(10.0)
        sent.append(_frames(station, clicked))

    assert sent[0] == sent[1]
    assert [bool(data) for *_, data in sent[0]] == [True, False]


async def _key_after_a_click(
    station: _Station, *, pressed_after: float, refused: bool, watched: bool
) -> tuple[Any, ...]:
    """A command, then PTT ON and OFF through the real authority and lane."""
    clock, rig = station.clock, station.rig
    assert station.real_interval > 0
    station.radio._civ_min_interval = station.real_interval
    if not watched:
        station.radio._civ_runtime.write_outcomes = _NoOutcomes()  # type: ignore[assignment]
    authority = ManagedTxAuthority(
        ManagedTxEffectLane(station.radio, clock=clock),
        FakeConfigStore(None),  # type: ignore[arg-type]
        TxAbortFence(),
        provider_generation=1,
        clock=clock,
    )
    rig.mode = "refuse"
    rig.refuse_ptt_on = refused
    clicked = clock()
    await station.click("set_nb", on=True)
    await clock.elapse(pressed_after)
    if pressed_after > 0.5:
        # The moment at which a second reading, if there were one, is lost.
        rig.mode = "silent"
        await clock.elapse(0.05)
    key = await authority.submit_ptt(True, "page")
    await clock.elapse(0.4)
    assert key.settlement_done
    keyed = await key.wait_settlement()
    release = await authority.submit_ptt(False, "page")
    await clock.elapse(10.0)
    assert release.settlement_done
    freed = await release.wait_settlement()
    await authority.close()
    assert rig.keyed == 0
    return (
        keyed and keyed.result,
        release.outcome,
        freed and freed.result,
        _frames(station, clicked),
    )


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("pressed_after", [0.0, 0.02, 0.05, 0.2, 0.505])
async def test_a_key_after_a_click_is_what_it_is_without_the_outcome_code(
    station_for: Callable[..., _Station], pressed_after: float, refused: bool
) -> None:
    """The same results, and every frame, the OFF too, at the same time."""
    watched, plain = [
        await _key_after_a_click(
            station_for(), pressed_after=pressed_after, refused=refused, watched=watched
        )
        for watched in (True, False)
    ]

    assert watched == plain
    assert (0x1C, 0x00, b"\x01") in [frame[1:] for frame in watched[-1]]


@pytest.mark.parametrize("how", ["error", "cancelled"])
async def test_a_write_that_fails_on_the_link_leaves_nothing_behind(
    station_for: Callable[..., _Station], how: str
) -> None:
    station = station_for()
    runtime = station.radio._civ_runtime
    failure = OSError("USB write failed")
    if how == "error":
        station.rig.failure = failure
    else:
        station.rig.drain = asyncio.Event()
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(0.1)
    if how == "cancelled":
        assert runtime.write_outcomes._watches
        await runtime.stop_worker()

    _, state, outcome = await station.outcome(command_id)

    assert (state, outcome) == ("failed", None)
    assert runtime.write_outcomes._watches == {}
    [raised] = station.errors
    if how == "error":
        assert raised is failure
    else:
        assert isinstance(raised, RigplaneConnectionError)


async def test_a_command_held_past_its_limit_is_never_written(
    station_for: Callable[..., _Station],
) -> None:
    """Another frame keeps the commander busy for more than ten seconds."""
    station = station_for()
    drain = station.rig.drain = asyncio.Event()
    blocker = asyncio.ensure_future(
        station.radio.send_civ(0x14, sub=0x02, data=b"\x01\x00", wait_response=False)
    )
    await station.clock.elapse(0.0)
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(10.1)
    assert station.ended(command_id) == []
    drain.set()
    await blocker

    after, state, _ = await station.outcome(command_id)

    assert (state, after < 10.2) == ("failed", True)
    assert [frame.sub for _, frame in station.rig.sent] == [0x02]
    [notice] = station.told("notification")
    assert notice["params"] == {"reason": "queued command expired before dispatch"}


async def test_a_raw_write_of_the_same_field_ends_the_proof(
    station_for: Callable[..., _Station],
) -> None:
    station = station_for()
    station.rig.mode = "silent"
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(0.2)
    assert station.rig.questions(_NB)

    await station.radio.send_civ(0x16, sub=_NB, data=b"\x01", wait_response=False)
    after, state, outcome = await station.outcome(command_id)

    assert (state, outcome, after < 0.3) == ("timed_out", "unverifiable", True)
    assert station.told("notification") == []


@pytest.mark.parametrize(
    ("asked_later", "expected"), [(False, "unverifiable"), (True, "reconciled")]
)
async def test_a_radio_that_applies_late_is_never_called_a_refusal(
    station_for: Callable[..., _Station], asked_later: bool, expected: str
) -> None:
    """It confirms at once; its first reading still shows the old value."""
    station = station_for()
    station.rig.apply_after = 0.2
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(1.0)
    assert station.rig.questions(_NB)
    assert station.ended(command_id) == []
    if asked_later:
        await station.radio.send_civ(0x16, sub=_NB, wait_response=False)

    _, state, outcome = await station.outcome(command_id)

    assert (outcome or state) == expected
    assert station.told("notification") == []


async def test_of_two_quick_toggles_the_first_is_superseded(
    station_for: Callable[..., _Station],
) -> None:
    station = station_for()
    station.rig.latency = 0.1
    first = await station.click("set_nb", on=True)
    await station.clock.elapse(0.05)
    second = await station.click("set_nb", on=False)

    assert (await station.outcome(second))[1] == "reconciled"
    [(_, event)] = station.ended(first)
    assert event.state == "superseded"
    assert station.told("notification") == []


async def test_main_and_sub_are_proved_apart(
    station_for: Callable[..., _Station],
) -> None:
    station = station_for("IC-7610")
    station.rig.modes[_NB, 1] = "refuse"
    main = await station.click("set_nb", receiver=0, on=True)
    sub = await station.click("set_nb", receiver=1, on=True)

    assert (await station.outcome(sub))[1:] == ("failed", "not_applied")
    [(_, event)] = station.ended(main)
    assert event.state == "reconciled"
    [notice] = station.told("notification")
    assert (notice["params"]["control"], notice["params"]["receiver"]) == ("nb", 1)


async def test_a_reply_that_names_no_receiver_is_no_proof_on_a_dual_radio(
    station_for: Callable[..., _Station],
) -> None:
    station = station_for("IC-7610")
    station.rig.modes[_NB, 0] = "silent"
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(4.5)
    station.rig.say(SimpleNamespace(command=0x16, sub=_NB, receiver=None), b"\x01")

    _, state, outcome = await station.outcome(command_id)

    assert (state, outcome) == ("timed_out", "no_answer")


async def test_a_new_session_ends_the_proof_once(
    station_for: Callable[..., _Station],
) -> None:
    station = station_for()
    station.rig.latency = 0.3
    command_id = await station.click("set_agc", mode=2)
    await station.clock.elapse(0.2)

    station.radio._civ_runtime.advance_generation("test reconnect")
    after, state, outcome = await station.outcome(command_id)
    assert (state, outcome, after < 0.3) == ("failed", "commandInvalidated", True)

    again = await station.click("set_agc", mode=1)
    assert (await station.outcome(again))[1] == "reconciled"


async def test_ptt_off_leaves_at_once_while_a_proof_is_running(
    station_for: Callable[..., _Station],
) -> None:
    station = station_for()
    station.rig.mode = "silent"
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(0.5)
    assert station.ended(command_id) == []

    pressed = station.clock()
    await station.radio._send_civ_raw(
        build_civ_frame(
            station.radio._radio_addr, CONTROLLER_ADDR, 0x1C, sub=0x00, data=b"\x00"
        ),
        wait_response=False,
        priority=Priority.FORCE_RELEASE,
    )

    at, frame = station.rig.sent[-1]
    assert (frame.command, frame.data, at) == (0x1C, b"\x00", pressed)
    assert (await station.outcome(command_id))[2] == "no_answer"


async def _meanwhile(station: _Station, what: str) -> None:
    radio, rig = station.radio, station.rig
    if what == "mode write":
        await radio.send_civ(0x06, data=b"\x03\x01", wait_response=False)
    elif what == "af level write":
        await radio.send_civ(0x14, sub=0x01, data=b"\x01\x00", wait_response=False)
    elif what == "mode broadcast":
        rig._deliver(
            build_civ_frame(0x00, radio._radio_addr, 0x01, data=b"\x03\x01"), 0.0
        )
    else:
        hz = 14_074_000 if what == "same frequency" else 7_074_000
        rig.say(SimpleNamespace(command=0x03, sub=None, receiver=None), bcd_encode(hz))


@pytest.mark.parametrize(
    ("what", "moved", "expected"),
    [
        ("mode write", True, "unverifiable"),
        ("mode write", False, "unverifiable"),
        ("mode broadcast", True, "unverifiable"),
        ("mode broadcast", False, "unverifiable"),
        ("new frequency", True, "unverifiable"),
        ("first frequency", True, "unverifiable"),
        ("same frequency", True, "not_applied"),
        ("af level write", True, "not_applied"),
    ],
)
async def test_another_value_after_a_context_change_is_no_refusal(
    station_for: Callable[..., _Station], what: str, moved: bool, expected: str
) -> None:
    """A radio keeps AGC per mode: a mode change may bring another value."""
    station = station_for()
    station.paused = True
    if what != "first frequency":
        # The store takes a frequency only together with its mode.
        for command, data in ((0x03, bcd_encode(14_074_000)), (0x04, b"\x01\x01")):
            station.rig.say(
                SimpleNamespace(command=command, sub=None, receiver=None), data
            )
        await station.clock.elapse(0.05)
        path = FieldPath.active("0", "freq_mode", "freq_hz")
        assert station.radio._state_store.field(path).value == 14_074_000
    command_id = await station.click("set_agc", mode=3)
    await station.clock.elapse(0.1)
    await _meanwhile(station, what)
    if moved:
        station.rig.values[_AGC, 0] = 1
    await station.clock.elapse(0.5)
    assert station.ended(command_id) == []
    station.paused = False

    after, state, outcome = await station.outcome(command_id)

    assert (outcome or state, after < 2.0) == (expected, True)
    notices = station.told("notification")
    assert len(notices) == (expected == "not_applied")


async def test_the_wanted_value_of_another_mode_is_no_proof(
    station_for: Callable[..., _Station],
) -> None:
    """AGC SLOW is refused; the operator changes to a mode that holds SLOW."""
    station = station_for()
    station.paused = True
    station.rig.mode = "refuse"
    command_id = await station.click("set_agc", mode=3)
    await station.clock.elapse(0.1)
    await _meanwhile(station, "mode broadcast")
    station.rig.values[_AGC, 0] = 3
    await station.clock.elapse(0.1)
    # An FB of any other command: the next equal frame is an answer.
    station.rig.bare(0xFB)
    station.paused = False

    _, state, outcome = await station.outcome(command_id)

    assert (state, outcome) == ("timed_out", "unverifiable")


async def test_a_failing_observer_does_not_stop_a_ptt_release(
    station_for: Callable[..., _Station],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    station = station_for()
    radio = station.radio
    runtime = radio._civ_runtime

    def fail(*_args: Any) -> None:
        raise RuntimeError("observer")

    for name in (
        "before_send",
        "after_send",
        "note_frame",
        "settle",
        "drop_session",
    ):
        monkeypatch.setattr(runtime.write_outcomes, name, fail)

    await radio._send_civ_raw(
        build_civ_frame(
            radio._radio_addr, CONTROLLER_ADDR, 0x1C, sub=0x00, data=b"\x00"
        ),
        wait_response=False,
        priority=Priority.FORCE_RELEASE,
    )
    _, frame = station.rig.sent[-1]
    assert (frame.command, frame.data) == (0x1C, b"\x00")

    await radio.send_civ(0x1C, sub=0x00, wait_response=False)
    owed = runtime._ptt_reply_ledger.owed_count
    assert owed
    await runtime._route_civ_frame(
        parse_civ_frame(
            build_civ_frame(
                CONTROLLER_ADDR, radio._radio_addr, 0x1C, sub=0x00, data=b"\x00"
            )
        ),
        generation=radio._civ_epoch,
    )
    assert runtime._ptt_reply_ledger.owed_count == owed - 1
    epoch = radio._civ_epoch
    runtime.advance_generation("test reconnect")
    assert radio._civ_epoch == epoch + 1
    assert "write outcome: observer failed" in caplog.text


@pytest.mark.parametrize("model", ["IC-9700", "IC-7110"])
async def test_a_receiver_that_cannot_be_read_ends_at_once(
    station_for: Callable[..., _Station], model: str
) -> None:
    station = station_for(model)
    assert "set_nb" in physical_write_outcome_commands(station.radio)
    observe_selected_receiver(station.radio, 1)

    after, state, outcome = await station.outcome(
        await station.click("set_nb", receiver=1, on=True)
    )

    assert (state, outcome, after < 0.5) == ("timed_out", "unverifiable", True)
    assert station.told("notification") == []


async def test_a_write_that_overtakes_the_drain_ends_the_first_proof(
    station_for: Callable[..., _Station],
) -> None:
    """Bytes leave in send order, whenever the transport returns."""
    station = station_for()
    station.rig.mode = "refuse"
    drain = station.rig.drain = asyncio.Event()
    command_id = await station.click("set_nb", on=True)
    await station.clock.elapse(0.1)
    await station.radio.send_civ_transaction(0x16, sub=_NB, data=b"\x01", expect="none")
    assert station.ended(command_id) == []
    drain.set()

    after, state, outcome = await station.outcome(command_id)

    assert (state, outcome, after < 0.5) == ("timed_out", "unverifiable", True)


@pytest.mark.parametrize(
    ("name", "params", "garble"),
    [
        ("set_nb", {"on": True}, b"\x02"),
        ("set_nb", {"on": True}, b"\x01\x00"),
        ("set_nb", {"on": True}, b""),
        ("set_agc", {"mode": 3}, b"\x09"),
    ],
)
async def test_a_malformed_reply_proves_nothing(
    station_for: Callable[..., _Station],
    name: str,
    params: dict[str, Any],
    garble: bytes,
) -> None:
    station = station_for()
    station.rig.garble = garble

    _, state, outcome = await station.outcome(await station.click(name, **params))

    assert (state, outcome) == ("timed_out", "unverifiable")


@pytest.mark.parametrize(
    ("model", "commands"),
    [
        ("IC-7610", ["set_agc", "set_nb", "set_nr"]),
        ("IC-705", ["set_agc", "set_nb", "set_nr"]),
        # The profile names AGC writes as not applied over LAN, and NR as not read.
        ("G7250", ["set_nb"]),
        ("X6100", []),
    ],
)
def test_the_commands_this_radio_proves(model: str, commands: list[str]) -> None:
    radio = IcomRadio("192.0.2.1", model=model, timeout=2.0)

    assert sorted(physical_write_outcome_commands(radio)) == commands


def test_the_same_radio_over_usb_proves_agc_too() -> None:
    radio = XieguSerialRadio(device="/dev/ttyUSB0", model="G7250")

    assert physical_write_outcome_commands(radio) == {"set_agc", "set_nb"}

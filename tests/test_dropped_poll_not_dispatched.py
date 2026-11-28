"""A poll the commander drops at its cap is not reported as dispatched.

MOR-2602. The commander drops a fire-and-forget BACKGROUND send once 64 are
already in flight, and that drop used to look exactly like a send that was
enqueued: the executor appended the path to ``sent``, and the drain recorded
a dispatch. The field then sat stale for max_age plus the healthy-link grace.

These tests drive the real executor and the real drain against a real
commander sitting at the cap. The commander and the poller's sender are not
mocked. All clock-dependent code runs on the shared ``VirtualClock``
(``rigplane.testing.timing``); the commander's gate is a real asyncio-task
event awaited with ``await_until`` (1.0 s bound, as before).
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

import rigplane.core.acquisition_drain as acquisition_drain_module
import rigplane.core.state_store as state_store_module
import rigplane.web.radio_poller as radio_poller_module
from rigplane.commands.command_map import CommandMap
from rigplane.commands.commander import IcomCommander, Priority, _MAX_BG_INFLIGHT
from rigplane.core.acquisition_scheduler import (
    AcquisitionPriority,
    AcquisitionScheduler,
    AcquisitionStatus,
    StateFreshnessService,
)
from rigplane.core.state_store import StateStore
from rigplane.core.state_acquisition_policy import (
    AcquisitionPolicy,
    FieldCapability,
    RadioAcquisitionProfile,
)
from rigplane.core.state_diagnostics import StateDiagnosticsRecorder
from rigplane.core.radio_state import RadioState
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.types import CivFrame
from rigplane.profiles import RadioProfile
from rigplane.runtime._poller_types import CommandQueue
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.radio_poller import RadioPoller

_FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
_MODE = FieldPath.active("main", "freq_mode", "mode")


class _CapRadio:
    """A radio whose CI-V lane is a real commander held at the background cap."""

    def __init__(self, commander: IcomCommander) -> None:
        self._commander = commander
        self.seen: list[Priority] = []
        self.profile = RadioProfile(
            id="cap-test",
            model="Cap Test",
            civ_addr=0x98,
            receiver_count=1,
            capabilities=frozenset(),
            cmd29_routes=frozenset(),
            command_map=CommandMap(
                {
                    "get_selected_freq": (0x25, 0x00),
                    "get_selected_mode": (0x26, 0x00),
                }
            ),
        )
        self.capabilities: set[str] = set()
        self.connected = True
        self.radio_ready = True

    async def send_civ(
        self,
        command: int,
        sub: int | None = None,
        data: bytes | None = None,
        *,
        wait_response: bool = True,
        priority: Priority = Priority.NORMAL,
        wait_dispatch: bool = True,
    ) -> CivFrame | None:
        self.seen.append(priority)
        payload = bytes([command])
        if sub is not None:
            payload += bytes([sub])
        if data:
            payload += data
        return await self._commander.send(
            payload,
            priority=priority,
            wait_response=wait_response,
            wait_dispatch=wait_dispatch,
        )


_CADENCE = 1.0  # LIVE class nominal cadence for an active freq_hz path


def _profile(*paths: FieldPath) -> RadioAcquisitionProfile:
    polled = paths or (_FREQ,)
    return RadioAcquisitionProfile(
        provider="icom_civ",
        capabilities=tuple(FieldCapability(path=path, polling=True) for path in polled),
        default_policy=AcquisitionPolicy(),
    )


def _scheduler(*, paths: tuple[FieldPath, ...] = ()) -> AcquisitionScheduler:
    # No explicit clock: the default freshness clock reads the scoped
    # ``state_store`` module time, i.e. the shared virtual clock below.
    return AcquisitionScheduler(profile=_profile(*paths))


def _scope_virtual_time(monkeypatch: pytest.MonkeyPatch, clock: VirtualClock) -> None:
    """Drive every clock the acquisition drain reads from one virtual clock.

    The drain expiry (``acquisition_drain``) and the poller's gates
    (``radio_poller``) must share one time domain with the schedulers' and
    stores' default freshness clocks (``state_store``). ``state_store``
    imports ``time`` but not ``asyncio``, so the public ``scope_to`` cannot
    target it directly (it sets both names with ``raising=True``): build the
    shared views on a probe, then install only the ``time`` view the module
    has — the same pattern as
    ``test_radio_poller_coverage._scope_virtual_time``.
    """
    clock.scope_to(monkeypatch, radio_poller_module)
    clock.scope_to(monkeypatch, acquisition_drain_module)
    probe = SimpleNamespace(time=None, asyncio=None)
    clock.scope_to(monkeypatch, probe)
    monkeypatch.setattr(state_store_module, "time", probe.time)


async def _fill_background_cap(commander: IcomCommander) -> None:
    for index in range(_MAX_BG_INFLIGHT):
        dropped = await commander.send(
            f"fill-{index}".encode(),
            priority=Priority.BACKGROUND,
            wait_response=False,
            wait_dispatch=False,
        )
        assert dropped is None


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_poll_dropped_at_the_commander_cap_is_not_dispatched(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = VirtualClock(start=100.0)
    _scope_virtual_time(monkeypatch, clock)
    started = asyncio.Event()
    release = asyncio.Event()

    async def execute(cmd: bytes, wait_response: bool = True) -> CivFrame | None:
        if cmd == b"gate":
            started.set()
            await release.wait()
        return CivFrame(to_addr=0xE0, from_addr=0x98, command=0xFB, sub=None, data=b"")

    commander = IcomCommander(execute)
    commander.start()
    try:
        gate = asyncio.create_task(commander.send(b"gate", priority=Priority.NORMAL))
        await await_until(
            started.is_set,
            timeout=1.0,
            description="the gate send to reach the executor",
        )
        await _fill_background_cap(commander)

        scheduler = _scheduler()
        store = StateStore()
        service = StateFreshnessService(store=store, scheduler=scheduler)
        radio = _CapRadio(commander)
        radio._acquisition_scheduler = scheduler  # type: ignore[attr-defined]
        recorder = StateDiagnosticsRecorder(enabled=True)
        poller = RadioPoller(
            radio,  # type: ignore[arg-type]
            CommandQueue(),
            radio_state=RadioState(),
            state_store=store,
            diagnostics=recorder,
            clock=clock,
        )

        service.tick(now=clock())
        with caplog.at_level(logging.DEBUG):
            await poller._send_query()  # noqa: SLF001

        dropped = scheduler.pending_requests()
        assert dropped == ()
        assert poller._acquisition_in_flight == {}  # noqa: SLF001
        assert [
            event.kind
            for event in recorder.events()
            if event.kind == "acquisition_request_sent"
        ] == []
        # MOR-2629: assert only on the loggers this code path owns. A bare
        # ``caplog.records == []`` also sees foreign records — e.g. another
        # test's Radio warning at GC time — and flakes. Exact names: a
        # ``rigplane.`` prefix would match the flake source too.
        own_records = [
            record
            for record in caplog.records
            if record.name
            in {
                "rigplane.web.radio_poller",
                "rigplane.core.acquisition_drain",
                "rigplane.core.acquisition_scheduler",
                "rigplane.core.state_store",
            }
        ]
        assert own_records == []

        # One cadence later the dropped path goes out again, well before
        # max_age (the LIVE class TTL, 1 s) plus the 6 s healthy-link grace.
        release.set()
        await gate
        await commander.stop()
        commander._bg_inflight = 0  # noqa: SLF001
        commander.start()
        clock.advance(_CADENCE + 0.01)
        scheduler.due_requests(now=clock())
        assert scheduler.pending_requests() != ()
        await poller._send_query()  # noqa: SLF001
        in_flight = poller._acquisition_in_flight  # noqa: SLF001
        assert len(in_flight) == 1
        assert _FREQ in next(iter(in_flight.values()))[0]
    finally:
        release.set()
        await gate
        await commander.stop()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_command_priority_request_reaches_the_commander_as_normal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = VirtualClock(start=100.0)
    _scope_virtual_time(monkeypatch, clock)

    async def execute(cmd: bytes, wait_response: bool = True) -> CivFrame | None:
        return CivFrame(to_addr=0xE0, from_addr=0x98, command=0xFB, sub=None, data=b"")

    commander = IcomCommander(execute)
    commander.start()
    try:
        scheduler = _scheduler()
        queued = scheduler.ensure_fresh(
            _FREQ,
            max_age=5.0,
            priority=AcquisitionPriority.COMMAND,
            reason="post_write:set_freq",
        )
        assert queued.status is AcquisitionStatus.QUEUED
        radio = _CapRadio(commander)
        radio._acquisition_scheduler = scheduler  # type: ignore[attr-defined]
        poller = RadioPoller(
            radio,  # type: ignore[arg-type]
            CommandQueue(),
            radio_state=RadioState(),
            clock=clock,
        )

        await poller._send_query()  # noqa: SLF001
    finally:
        await commander.stop()

    assert radio.seen == [Priority.NORMAL]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_later_path_dropped_at_the_cap_is_not_dispatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = VirtualClock(start=100.0)
    _scope_virtual_time(monkeypatch, clock)
    started = asyncio.Event()
    release = asyncio.Event()

    async def execute(cmd: bytes, wait_response: bool = True) -> CivFrame | None:
        if cmd == b"gate":
            started.set()
            await release.wait()
        return CivFrame(to_addr=0xE0, from_addr=0x98, command=0xFB, sub=None, data=b"")

    commander = IcomCommander(execute)
    commander.start()
    try:
        gate = asyncio.create_task(commander.send(b"gate", priority=Priority.NORMAL))
        await await_until(
            started.is_set,
            timeout=1.0,
            description="the gate send to reach the executor",
        )
        for index in range(_MAX_BG_INFLIGHT - 1):
            queued = await commander.send(
                f"fill-{index}".encode(),
                priority=Priority.BACKGROUND,
                wait_response=False,
                wait_dispatch=False,
            )
            assert queued is None

        scheduler = _scheduler(paths=(_FREQ, _MODE))
        store = StateStore()
        service = StateFreshnessService(store=store, scheduler=scheduler)
        radio = _CapRadio(commander)
        radio._acquisition_scheduler = scheduler  # type: ignore[attr-defined]
        poller = RadioPoller(
            radio,  # type: ignore[arg-type]
            CommandQueue(),
            radio_state=RadioState(),
            state_store=store,
            clock=clock,
        )

        service.tick(now=clock())
        await poller._send_query()  # noqa: SLF001

        pending = scheduler.pending_requests()
        assert len(pending) == 1
        request = pending[0]
        assert scheduler.may_credit(request, observation_timestamp=clock())
        dispatched = scheduler._dispatch_by_request_id[request.id]  # noqa: SLF001
        assert set(dispatched) == {_FREQ}
        in_flight = poller._acquisition_in_flight[request.id]  # noqa: SLF001
        assert in_flight[0] == frozenset({_FREQ})

        release.set()
        await gate
        await commander.stop()
        commander._bg_inflight = 0  # noqa: SLF001
        commander.start()
        await poller._send_query()  # noqa: SLF001

        in_flight = poller._acquisition_in_flight[request.id]  # noqa: SLF001
        assert in_flight[0] == frozenset({_FREQ, _MODE})
        dispatched = scheduler._dispatch_by_request_id[request.id]  # noqa: SLF001
        assert set(dispatched) == {_FREQ, _MODE}
    finally:
        release.set()
        await gate
        await commander.stop()

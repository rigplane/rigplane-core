"""MOR-5731: demanded scope flags are re-proved after invalidation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import replace
from typing import Any

import pytest

from rigplane.core.exceptions import CommandError, TimeoutError as RadioTimeoutError
from rigplane.runtime.scope_session import (
    SCOPE_RECOVERY_SILENCE_SECONDS,
    ScopeSession,
    ScopeSetting,
    ScopeState,
    ScopeValue,
)
from rigplane.scope import ScopeFrame
from rigplane.scope.models import ScopeDemand
from rigplane.testing.timing import VirtualClock
from rigplane.web.server import WebServer
from test_web_server_coverage import (
    _elapse_scope_windows,
    _feed_scope_health,
    _live_scope_frame,
    _scope_hidden_verdict,
    _virtual_scope_server,
)


class _Flags:
    def __init__(self) -> None:
        self.state = ScopeState(True, True)
        self.events: list[object] = []
        self.apply = True
        self.failure: Exception | None = None

    async def read(self) -> ScopeState:
        self.events.append("read")
        if self.failure is not None:
            raise self.failure
        return self.state

    async def write(self, name: ScopeSetting, value: ScopeValue, receiver: int) -> None:
        self.events.append((name, value, receiver))
        if self.apply and name != "fixed_edge":
            self.state = replace(self.state, **{name: value})


async def _demanded_session(clock: VirtualClock, flags: _Flags) -> ScopeSession:
    session = ScopeSession(
        flags.read,
        flags.write,
        ready=True,
        clock=clock,
        silence_seconds=1,
        disable_grace_seconds=0,
    )
    await session.set_output(True)
    return session


async def _run_monitor(srv: WebServer, coro: Awaitable[None]) -> None:
    monitor = asyncio.create_task(srv._scope_health_monitor())
    try:
        await coro
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


def _fresh_civ(radio: Any, clock: VirtualClock) -> None:
    radio.last_valid_frame_monotonic = clock()


async def test_invalidate_reads_before_reasserting_scope(virtual_clock) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    flags.events.clear()
    flags.state = ScopeState(False, False)
    session.invalidate_now(connection_epoch=1)

    await session.set_ready(True)

    assert flags.events == [
        "read",
        ("scope_on", True, 0),
        ("output_on", True, 0),
    ]
    assert session.enabled is True
    fact = session.health(civ_flowing=True)
    assert fact.hidden is None
    assert session._reread_pending

    flags.events.clear()
    await session.reconcile()

    assert flags.events == ["read"]
    assert session.health(civ_flowing=True).hidden is False
    assert not session._reread_pending
    assert session._unverified_writes == 0
    flags.events.clear()
    await session.reconcile()
    assert flags.events == []


async def test_civ_gap_preserves_user_scope_off_intent(
    virtual_clock: VirtualClock,
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    await session.configure(scope_on=False)
    flags.events.clear()
    previous = virtual_clock()
    virtual_clock.advance(SCOPE_RECOVERY_SILENCE_SECONDS + 1)

    session.on_civ_activity(previous, virtual_clock())
    await session.reconcile()

    assert session._recovery_at is session._recovery_deadline is None
    assert session._desired[0, "scope_on"] is False
    assert flags.state == ScopeState(False, True)
    assert flags.events == []


@pytest.mark.parametrize("civ_observations", [False, True])
async def test_reconnect_read_preserves_user_enable_intent(
    virtual_clock, civ_observations: bool
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    if civ_observations:
        read = flags.read

        async def observed_read() -> ScopeState:
            state = await read()
            session.observe("scope_on", state.scope_on)
            session.observe("output_on", state.output_on)
            return state

        session._read = observed_read
    await session.configure(scope_on=True)
    assert session._desired[0, "scope_on"] is True
    flags.state = ScopeState(False, False)
    session.invalidate_now(connection_epoch=1)
    assert session._acked[0, "scope_on"] is True
    flags.events.clear()

    await session.set_ready(True)

    assert flags.events == [
        "read",
        ("scope_on", True, 0),
        ("output_on", True, 0),
    ]
    assert session._desired[0, "scope_on"] is True
    assert flags.state == ScopeState(True, True)
    assert session.observed == ScopeState(True, True)
    assert session._reread_pending
    flags.events.clear()

    await session.reconcile()

    assert flags.events == ["read"]
    assert session._desired[0, "scope_on"] is True
    assert not session._reread_pending


@pytest.mark.parametrize(
    "state", [ScopeState(False, False), ScopeState(True, False)]
)
async def test_acked_but_unapplied_enable_is_retried(
    virtual_clock, state: ScopeState
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    flags.events.clear()
    flags.state = state
    flags.apply = False
    session.invalidate_now(connection_epoch=1)
    assert session._reread_pending
    session.observe("mode", 1)
    assert session.observed is not None
    assert session._reread_pending

    await session.set_ready(True)

    assert flags.events.count("read") == 1
    assert ("output_on", True, 0) in flags.events
    assert session._reread_pending
    assert session.enabled is True
    fact = session.health(civ_flowing=True)
    assert fact.hidden is None
    session.invalidate_now(connection_epoch=1)
    assert session._reread_pending
    flags.events.clear()
    flags.apply = True
    await session.reconcile()

    assert flags.events[0] == "read"
    assert ("output_on", True, 0) in flags.events
    assert flags.state.scope_on and flags.state.output_on
    assert flags.events.count("read") == 1
    assert session._reread_pending
    flags.events.clear()
    await session.reconcile()
    assert flags.events == ["read"]
    assert not session._reread_pending
    assert session._unverified_writes == 0
    assert session.health(civ_flowing=True).hidden is False
    flags.events.clear()
    await session.reconcile()
    assert flags.events == []


async def test_invalidate_kept_on_flags_need_no_writes(virtual_clock) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    flags.events.clear()
    session.invalidate_now(connection_epoch=1)

    await session.set_ready(True)

    assert flags.events == ["read"]
    assert not session._reread_pending
    flags.events.clear()
    await session.reconcile()
    assert flags.events == []


@pytest.mark.parametrize(
    "error", [TimeoutError, asyncio.TimeoutError, RadioTimeoutError, CommandError]
)
async def test_reconnect_read_failure_retries_without_writing(
    virtual_clock, error: type[Exception]
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    flags.events.clear()
    flags.state = ScopeState(False, False)
    flags.failure = error("booting")
    session.invalidate_now(connection_epoch=1)

    await session.set_ready(True)

    assert flags.events == ["read"]
    assert session._reread_pending
    flags.failure = None
    await session.reconcile()
    assert flags.events[1:4] == [
        "read",
        ("scope_on", True, 0),
        ("output_on", True, 0),
    ]
    assert flags.events.count("read") == 2


@pytest.mark.parametrize(
    "state", [ScopeState(False, False), ScopeState(True, False)]
)
async def test_persistent_refusal_reads_once_per_tick(
    virtual_clock, state: ScopeState
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    flags.state = state
    flags.apply = False
    session.invalidate_now(connection_epoch=1)
    await session.set_ready(True)
    fact = session.health(civ_flowing=True)
    assert fact.hidden is None

    for _ in range(4):
        flags.events.clear()
        await session.reconcile()
        expected: list[object] = ["read"]
        if not state.scope_on:
            expected.append(("scope_on", True, 0))
        expected.append(("output_on", True, 0))
        assert flags.events == expected
        assert session._reread_pending
        assert flags.state == state
        assert session.enabled is True

    session.invalidate_now(connection_epoch=2)
    assert session._unverified_writes == 0
    await session.set_ready(True)
    assert session.health(civ_flowing=True).hidden is None


@pytest.mark.parametrize(
    "error", [TimeoutError, asyncio.TimeoutError, RadioTimeoutError, CommandError]
)
async def test_next_tick_read_failure_is_retried(
    virtual_clock, error: type[Exception]
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    flags.state = ScopeState(False, False)
    flags.apply = False
    session.invalidate_now(connection_epoch=1)
    flags.events.clear()
    await session.set_ready(True)
    assert flags.events == [
        "read",
        ("scope_on", True, 0),
        ("output_on", True, 0),
    ]
    flags.events.clear()
    flags.failure = error("boot read after ACK")

    await session.reconcile()

    assert flags.events == ["read"]
    assert session._reread_pending
    assert session.health(civ_flowing=True).hidden is None
    flags.events.clear()
    flags.failure = None
    flags.apply = True

    await session.reconcile()

    assert flags.events == [
        "read",
        ("scope_on", True, 0),
        ("output_on", True, 0),
    ]
    assert session._reread_pending
    flags.events.clear()
    await session.reconcile()
    assert flags.events == ["read"]
    assert not session._reread_pending
    flags.events.clear()
    await session.reconcile()
    assert flags.events == []


async def test_first_capture_after_invalidation_is_the_ticks_only_read(
    virtual_clock,
) -> None:
    flags = _Flags()
    flags.state = ScopeState(False, False)
    flags.apply = False
    session = ScopeSession(flags.read, flags.write, clock=virtual_clock)
    session.invalidate_now(connection_epoch=1)
    await session.set_demand(ScopeDemand(1, 1))

    await session.set_ready(True)

    assert flags.events == [
        "read",
        ("scope_on", True, 0),
        ("output_on", True, 0),
    ]
    assert session._reread_pending
    assert session._unverified_writes == 1
    assert session.health(civ_flowing=True).hidden is None


async def test_menu_guard_preserves_observed_flags_without_arming_reread(
    virtual_clock,
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    virtual_clock.advance(2)
    assert session.health(civ_flowing=True).hidden is True
    assert session.menu_guard_active()
    observed = session.observed
    flags.events.clear()

    session.invalidate_now(connection_epoch=1)
    await session.set_ready(True)

    assert session.observed is observed
    assert not session._reread_pending
    assert flags.events == []


async def test_completed_restore_clears_pending_reread(virtual_clock) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    flags.state = ScopeState(False, False)
    session.invalidate_now(connection_epoch=1)
    await session.set_ready(True)
    assert session._unverified_writes == 1
    session.suspend()
    await session.set_output(False)
    assert session._reread_pending

    await session.set_ready(True)

    assert not session.restoring
    assert not session._reread_pending
    assert session._unverified_writes == 0


@pytest.mark.parametrize("apply", [False, True], ids=["refusing", "applying"])
@pytest.mark.parametrize(
    "state", [ScopeState(False, False), ScopeState(True, False)]
)
async def test_monitor_publishes_enabling_before_verifying_flags(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    apply: bool,
    state: ScopeState,
) -> None:
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)
    session = srv._radio_scope_session
    assert isinstance(session, ScopeSession)
    flags = _Flags()
    flags.state = state
    flags.apply = apply
    monkeypatch.setattr(session, "_read", flags.read)
    monkeypatch.setattr(session, "_write", flags.write)
    session.invalidate_now(connection_epoch=1)
    monkeypatch.setattr(session, "_ready", True)
    ticks: asyncio.Queue[None] = asyncio.Queue()
    completed: asyncio.Queue[None] = asyncio.Queue()
    reconcile = session.reconcile

    async def gated_reconcile() -> None:
        await ticks.get()
        await reconcile()
        completed.put_nowait(None)

    monkeypatch.setattr(session, "reconcile", gated_reconcile)

    async def tick() -> None:
        _fresh_civ(radio, virtual_clock)
        _feed_scope_health(srv, _live_scope_frame())
        ticks.put_nowait(None)
        await completed.get()

    async def scenario() -> None:
        await tick()
        assert flags.events.count("read") == 1
        fact = session.health(civ_flowing=True)
        assert fact.hidden is None
        health = srv.build_public_state()["radioHealth"]
        assert health.get("scopeHidden") is not True

        for verification in range(2):
            flags.events.clear()
            await tick()
            health = srv.build_public_state()["radioHealth"]
            if apply:
                assert health.get("scopeHidden") is False
                assert not session._reread_pending
                assert flags.events == (["read"] if verification == 0 else [])
            else:
                assert flags.events.count("read") == 1
                assert ("output_on", True, 0) in flags.events

    await _run_monitor(srv, scenario())


@pytest.mark.parametrize(
    "state", [ScopeState(False, False), ScopeState(True, False)]
)
async def test_monitor_reproves_reconnect_until_flags_apply(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    state: ScopeState,
) -> None:
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)
    session = srv._radio_scope_session
    assert isinstance(session, ScopeSession)
    flags = _Flags()
    flags.state = state
    flags.apply = False
    monkeypatch.setattr(session, "_read", flags.read)
    monkeypatch.setattr(session, "_write", flags.write)
    session.invalidate_now(connection_epoch=1)
    await session.set_ready(True)

    async def scenario() -> None:
        await _elapse_scope_windows(
            virtual_clock,
            3,
            between=lambda: _fresh_civ(radio, virtual_clock),
        )
        assert "read" in flags.events
        assert session._reread_pending
        assert flags.state == state
        flags.apply = True
        await session.reconcile()

        def feed() -> None:
            _fresh_civ(radio, virtual_clock)
            _feed_scope_health(srv, _live_scope_frame())

        await _elapse_scope_windows(virtual_clock, 2, between=feed)
        assert flags.state == ScopeState(True, True)
        assert not session._reread_pending
        assert _scope_hidden_verdict(srv) is False
        health = srv.build_public_state()["radioHealth"]
        assert health.get("scopeHidden") is False

    await _run_monitor(srv, scenario())


@pytest.mark.parametrize("gap", [None, 5.0, 5.001])
async def test_civ_gap_must_exceed_recovery_threshold(
    virtual_clock: VirtualClock, gap: float | None
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    virtual_clock.advance(SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    now = virtual_clock()

    session.on_civ_activity(None if gap is None else now - gap, now)

    assert (session._recovery_at is not None) is (gap is not None and gap > 5.0)


@pytest.mark.parametrize("pixels", [b"", b"\x00\x00", b"\x01\x02"])
async def test_recovery_ends_on_frame_arrival_regardless_of_pixels(
    virtual_clock: VirtualClock, pixels: bytes
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    previous = virtual_clock()
    virtual_clock.advance(SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    session.on_civ_activity(previous, virtual_clock())
    flags.events.clear()
    await session.reconcile()
    assert session._recovery_at is not None

    virtual_clock.advance(1)
    session.on_frame(ScopeFrame(0, 1, 14_000_000, 14_350_000, pixels, not pixels))

    assert session._recovery_at is session._recovery_deadline is None
    assert session.health(civ_flowing=True).hidden is False
    virtual_clock.advance(SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    await session.reconcile()
    assert flags.events == ["read"]

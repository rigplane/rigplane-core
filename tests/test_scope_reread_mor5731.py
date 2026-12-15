"""MOR-5731: demanded scope flags are re-proved after invalidation."""

from __future__ import annotations

import asyncio

import pytest

from rigplane.core.exceptions import CommandError, TimeoutError as RadioTimeoutError
from rigplane.runtime.scope_session import ScopeSession, ScopeState
from rigplane.scope.models import ScopeDemand
from rigplane.testing.timing import VirtualClock
from test_scope_hidden_states_mor5640 import (
    _Writer,
    _demanded_session,
    _fresh_civ,
    _run_monitor,
    _scope_hidden_cause,
)
from test_web_server_coverage import (
    _elapse_scope_windows,
    _feed_scope_health,
    _live_scope_frame,
    _scope_hidden_verdict,
    _virtual_scope_server,
)


class _Flags(_Writer):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[object] = []
        self.apply = True
        self.failure: Exception | None = None

    async def read(self) -> ScopeState:
        self.events.append("read")
        if self.failure is not None:
            raise self.failure
        return self.state

    async def write(self, name, value, receiver) -> None:
        self.events.append((name, value, receiver))
        if self.apply:
            await super().write(name, value, receiver)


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
    assert fact.cause is None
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
    await session.user_enable()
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
    assert session._proven == (False, False)
    assert session.observed == ScopeState(True, True)
    assert session._reread_pending
    flags.events.clear()

    await session.reconcile()

    assert flags.events == ["read"]
    assert session._proven == (True, True)
    assert session._desired[0, "scope_on"] is True
    assert not session._reread_pending


async def test_broadcast_is_adopted_during_non_adopting_flag_read(
    virtual_clock,
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    await session.user_enable()
    assert session._desired[0, "scope_on"] is True
    reading = asyncio.Event()
    release = asyncio.Event()

    async def paused_read() -> ScopeState:
        reading.set()
        await release.wait()
        return await flags.read()

    session._read = paused_read
    task = asyncio.create_task(session._read_flags(adopt=False))
    try:
        await reading.wait()
        assert not task.done()
        session.observe("scope_on", False)
        assert session._desired[0, "scope_on"] is False
    finally:
        release.set()
        state = await task

    assert state.scope_on is True
    assert session._proven == (True, True)
    assert session.observed == state
    assert session._desired[0, "scope_on"] is False


@pytest.mark.parametrize(
    ("state", "cause"),
    [(ScopeState(False, False), "scope_off"), (ScopeState(True, False), "output_off")],
)
async def test_acked_but_unapplied_enable_is_retried(
    virtual_clock, state: ScopeState, cause: str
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
    assert fact.cause is None
    diagnostics = session.hidden_diagnostics()
    assert (diagnostics.scope_on, diagnostics.output_on) == (
        state.scope_on,
        state.output_on,
    )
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
    fact = session.health(civ_flowing=True)
    assert fact.hidden is True
    assert fact.cause == cause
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
    ("state", "cause"),
    [(ScopeState(False, False), "scope_off"), (ScopeState(True, False), "output_off")],
)
async def test_persistent_refusal_reads_once_per_tick(
    virtual_clock, state: ScopeState, cause: str
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    flags.state = state
    flags.apply = False
    session.invalidate_now(connection_epoch=1)
    await session.set_ready(True)
    fact = session.health(civ_flowing=True)
    assert fact.hidden is None
    assert fact.cause is None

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
        fact = session.health(civ_flowing=True)
        assert fact.hidden is True
        assert fact.cause == cause

    session.invalidate_now(connection_epoch=2)
    assert session._proven is None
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
    assert session.health(civ_flowing=True).cause == "scope_off"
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


async def test_menu_guard_preserves_proven_flags_without_arming_reread(
    virtual_clock,
) -> None:
    flags = _Flags()
    session = await _demanded_session(virtual_clock, flags)
    virtual_clock.advance(2)
    assert session.health(civ_flowing=True).cause == "silent"
    assert session.menu_guard_active()
    observed = session.observed
    proven = session._proven
    flags.events.clear()

    session.invalidate_now(connection_epoch=1)
    await session.set_ready(True)

    assert session.observed is observed
    assert session._proven is proven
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
    ("state", "cause"),
    [(ScopeState(False, False), "scope_off"), (ScopeState(True, False), "output_off")],
)
async def test_monitor_publishes_enabling_before_verifying_flags(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    apply: bool,
    state: ScopeState,
    cause: str,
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
        assert fact.cause is None
        health = srv.build_public_state()["radioHealth"]
        assert health.get("scopeHidden") is not True
        assert health.get("scopeHiddenCause") is None

        for verification in range(2):
            flags.events.clear()
            await tick()
            health = srv.build_public_state()["radioHealth"]
            if apply:
                assert health.get("scopeHidden") is False
                assert health.get("scopeHiddenCause") is None
                assert not session._reread_pending
                assert flags.events == (["read"] if verification == 0 else [])
            else:
                assert health.get("scopeHidden") is True
                assert health.get("scopeHiddenCause") == cause
                assert flags.events.count("read") == 1
                assert ("output_on", True, 0) in flags.events

    await _run_monitor(srv, scenario())


@pytest.mark.parametrize(
    ("state", "cause"),
    [(ScopeState(False, False), "scope_off"), (ScopeState(True, False), "output_off")],
)
async def test_monitor_reproves_reconnect_and_clears_hidden(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    state: ScopeState,
    cause: str,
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
        assert _scope_hidden_verdict(srv) is True
        assert _scope_hidden_cause(srv) == cause
        health = srv.build_public_state()["radioHealth"]
        assert (health["scopeHidden"], health["scopeHiddenCause"]) == (True, cause)
        flags.apply = True
        await session.reconcile()

        def feed() -> None:
            _fresh_civ(radio, virtual_clock)
            _feed_scope_health(srv, _live_scope_frame())

        await _elapse_scope_windows(virtual_clock, 2, between=feed)
        assert _scope_hidden_verdict(srv) is False
        assert _scope_hidden_cause(srv) is None
        health = srv.build_public_state()["radioHealth"]
        assert (health["scopeHidden"], health["scopeHiddenCause"]) == (False, None)

    await _run_monitor(srv, scenario())

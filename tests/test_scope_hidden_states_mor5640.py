"""MOR-5640: state-based panorama-hidden verdicts and the explicit enable.

Until now the overlay guessed one message ("scope is off on the radio —
menu") for every hidden case. The session now says WHY the demanded
panorama is hidden — the radio's panel scope reads OFF (0x27 0x10), its
waveform output reads OFF (0x27 0x11), or both read ON while frames stop
(``silent``, the MOR-3690 menu case) — the watchdog publishes the cause
as its own fact (``radioHealth.scopeHiddenCause``), and a flip to hidden
is logged at info and leaves a breadcrumb carrying the last 0x27
0x10/0x11 readbacks, the age of the newest frame, and whether the newest
pixel-bearing frames were all-zero.

The operator's "turn the panorama on" button is the scope WebSocket's
``enable`` control message: it reads 0x27 0x10/0x11 back and re-sends the
enable ONLY for what reads OFF. Being the user's explicit action, it may
write ``scope_on`` though the radio-is-authority adoption (MOR-4385)
governs automatic writes; the automatic menu guard stays unchanged.

The monitor tests run against three radio profiles (IC-705, IC-7610,
IC-9700) with faked hardware, on the suite's VirtualClock.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import runpy
from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import aiohttp
import pytest

from _scope_session_fake import attach_scope_session
from rigplane.core.exceptions import ConnectionError
from rigplane.core.state_pipeline_contracts import FieldPath, Observation
from rigplane.diagnostics import breadcrumbs
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime.scope_session import (
    ScopeHiddenDiagnostics,
    ScopeSession,
    ScopeSessionHealth,
    ScopeState,
)
from rigplane.scope import ScopeFrame
from rigplane.scope.models import ScopeDemand, ScopeTarget, Subscription, View
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.handlers.scope import ScopeHandler
from rigplane.web.protocol import (
    ScopeEnableRequest,
    ScopeEnableResult,
    decode_scope_enable,
    decode_scope_enable_result,
    decode_scope_frame_v2,
    decode_scope_granted,
    encode_scope_enable,
    encode_scope_enable_result,
    encode_scope_subscription,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import RadioHealthPublic
from test_scope_health_watchdog_mor3690 import (
    _e2e_scope_radio,
    _producer_live_frame,
    _scope_frame_sink,
)
from test_web_server import _addr
from test_web_server_coverage import (
    SCOPE_HIDDEN_PATH,
    _elapse_scope_windows,
    _feed_scope_health,
    _live_scope_frame,
    _scope_hidden_verdict,
    _scope_radio,
    _virtual_scope_server,
    _zero_scope_frame,
)

SCOPE_HIDDEN_CAUSE_PATH = FieldPath.parse("health.health.scope_hidden_cause")
ENABLE_GOLDEN = Path(__file__).parent / "fixtures/scope-wire/enable-control.json"
UPDATE_STATE_GOLDENS = "RIGPLANE_UPDATE_SCOPE_HIDDEN_CAUSE_WIRE"


def _visibility_document(document: dict[str, Any], revision: int) -> dict[str, Any]:
    """Keep the received visibility operations; pin delivery counters for replay.

    Other leaves belong to the poller and connection-health seams. Neither
    visibility path nor its value is synthesized here.
    """
    assert document["type"] == "delta"
    assert document["deltaVersion"] == 2
    paths = (
        ["radioHealth", "scopeHidden"],
        ["radioHealth", "scopeHiddenCause"],
    )
    operations = [item for item in document["set"] if item[0] in paths]
    assert [path for path, _ in operations] == list(paths)
    assert not any(path in paths for path in document.get("unset", []))
    normalized = {**document, "set": operations}
    normalized.pop("unset", None)
    for key in (
        "revision",
        "stateRevision",
        "freshnessRevision",
        "observationSeq",
        "transportSeq",
    ):
        assert isinstance(document[key], int)
        normalized[key] = revision
    return normalized


def test_enable_control_codecs_match_shared_golden() -> None:
    documents = json.loads(ENABLE_GOLDEN.read_text())
    request = ScopeEnableRequest()
    assert encode_scope_enable(request) == json.dumps(
        documents["request"], separators=(",", ":")
    )
    assert decode_scope_enable(encode_scope_enable(request)) == request
    assert (
        decode_scope_enable(json.dumps({**documents["request"], "future": 1}))
        == request
    )
    for name, result in (
        ("result", ScopeEnableResult(False, False, True)),
        ("scope_off", ScopeEnableResult(False, True, True)),
        ("output_off", ScopeEnableResult(True, False, True)),
        ("already_on", ScopeEnableResult(True, True, False)),
    ):
        assert encode_scope_enable_result(result) == json.dumps(
            documents[name], separators=(",", ":")
        )
        assert decode_scope_enable_result(encode_scope_enable_result(result)) == result
        assert (
            decode_scope_enable_result(json.dumps({**documents[name], "future": 1}))
            == result
        )
    generator = runpy.run_path(str(ENABLE_GOLDEN.parent / "generate.py"))
    assert generator["enable_documents"]() == documents


@pytest.fixture
async def virtual_clock() -> AsyncGenerator[VirtualClock, None]:
    """The suite's ``virtual_clock``, started on a whole second behind the host's uptime.

    These rows assert ages at exact window boundaries. The shared fixture starts
    at the uptime itself, from where ``(start + 10) - start`` can round above 10,
    so a row then fails on some hosts only (MOR-6611); whole numbers add exactly.
    Behind, because the state store snapshot reads ``time.monotonic()``: a clock
    ahead of it makes a fresh observation look newer than the snapshot.
    """
    clock = VirtualClock(start=64.0)
    loop = asyncio.get_running_loop()
    clock.install(loop)
    try:
        yield clock
    finally:
        clock.uninstall(loop)


@pytest.mark.parametrize(
    "document", [None, [], "enable", {}, {"type": "enable_result"}, {"type": True}]
)
def test_enable_request_rejects_malformed_documents(document: object) -> None:
    with pytest.raises(ValueError):
        decode_scope_enable(json.dumps(document))


@pytest.mark.parametrize("field", ["type", "scopeOn", "outputOn", "enabled"])
def test_enable_result_requires_every_field(field: str) -> None:
    document = json.loads(ENABLE_GOLDEN.read_text())["result"]
    del document[field]
    with pytest.raises(ValueError):
        decode_scope_enable_result(json.dumps(document))


@pytest.mark.parametrize("field", ["scopeOn", "outputOn", "enabled"])
@pytest.mark.parametrize("value", [None, 0, 1, "false", [], {}])
def test_enable_result_rejects_non_boolean_fields(field: str, value: object) -> None:
    document = json.loads(ENABLE_GOLDEN.read_text())["result"]
    document[field] = value
    with pytest.raises(ValueError):
        decode_scope_enable_result(json.dumps(document))


def _scope_hidden_cause(srv: WebServer) -> object:
    """The published scope-hidden-cause fact value, or None if never set."""
    for field in srv.command_state_store.snapshot().fields:
        if field.path == SCOPE_HIDDEN_CAUSE_PATH:
            return field.value
    return None


async def _run_monitor(srv: WebServer, coro) -> None:
    monitor = asyncio.create_task(srv._scope_health_monitor())  # noqa: SLF001
    try:
        await coro
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


def _fresh_civ(radio: object, clock: VirtualClock) -> None:
    """CI-V poll traffic keeps flowing while the radio sits in its menu."""
    radio.last_valid_frame_monotonic = clock()  # type: ignore[attr-defined]


def _refuse_scope_flag_writes(session: ScopeSession, *names: str) -> None:
    """Model a radio that KEEPS the setting off: it refuses (NAKs) Core's
    automatic re-assert of the given 0x27 0x10 / 0x27 0x11 writes, so the
    readback stays OFF across monitor windows."""
    from rigplane.core.exceptions import CommandRejectedError

    real_write = session._write  # noqa: SLF001

    async def refuse(name, value, receiver) -> None:
        if name in names:
            raise CommandRejectedError(f"radio keeps {name} off")
        await real_write(name, value, receiver)

    session._write = refuse  # noqa: SLF001


# ---------------------------------------------------------------------------
# Session-level: the cause behind a hidden verdict
# ---------------------------------------------------------------------------


class _Writer:
    """Read/write fake for session-level tests (the radio's 0x27 surface)."""

    def __init__(self, state: ScopeState | None = None) -> None:
        self.state = state or ScopeState(True, True)
        self.writes: list[tuple[str, bool, int]] = []

    async def read(self) -> ScopeState:
        return self.state

    async def write(self, name, value, receiver) -> None:
        self.writes.append((name, value, receiver))
        if name != "fixed_edge":
            self.state = replace(self.state, **{name: value})


async def _demanded_session(clock: VirtualClock, writer: _Writer) -> ScopeSession:
    session = ScopeSession(
        writer.read,
        writer.write,
        ready=True,
        clock=clock,
        silence_seconds=1,
        disable_grace_seconds=0,
    )
    await session.set_output(True)
    return session


async def test_scope_off_readback_is_named_not_silent(virtual_clock) -> None:
    """0x27 0x10 reads OFF: the verdict is hidden with cause scope_off."""
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    # The radio reports its panel scope off; the adoption takes it (MOR-4385).
    session.observe("scope_on", False)
    virtual_clock.advance(5)

    fact = session.health(civ_flowing=True)

    assert fact.hidden is True
    assert fact.cause == "scope_off"
    # The menu guard stays the silent branch's own: this verdict arms nothing.
    assert not session.menu_guard_active()


async def test_output_off_readback_is_named_not_silent(virtual_clock) -> None:
    """0x27 0x11 reads OFF: the verdict is hidden with cause output_off.

    Before MOR-5640 this case was never judged (hidden was None): the
    overlay fell back to the generic disconnect message.
    """
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    session.observe("output_on", False)
    virtual_clock.advance(5)

    fact = session.health(civ_flowing=True)

    assert fact.hidden is True
    assert fact.cause == "output_off"


async def test_both_on_without_frames_is_silent(virtual_clock) -> None:
    """Both readbacks ON, frames stop, CI-V flows: the menu case, silent."""
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    virtual_clock.advance(5)

    fact = session.health(civ_flowing=True)

    assert fact.hidden is True
    assert fact.cause == "silent"
    assert session.menu_guard_active()  # unchanged: the guard stays this branch


async def test_new_frame_restores_silent_guard_deferral(
    virtual_clock: VirtualClock,
) -> None:
    session = await _demanded_session(virtual_clock, _Writer())

    async def silent_tick() -> ScopeSessionHealth:
        virtual_clock.advance(2)
        await session.refresh_hidden_flags(link_flowing=lambda: True, silence_seconds=1)
        return session.health(civ_flowing=True, defer_silent_guard=True)

    assert (await silent_tick()).hidden is None
    assert not session.menu_guard_active()

    session.on_frame(_live_scope_frame())
    assert (await silent_tick()).hidden is None
    assert not session.menu_guard_active()

    assert (await silent_tick()).cause == "silent"
    assert session.menu_guard_active()


async def test_no_active_demand_is_never_judged(virtual_clock) -> None:
    """A restored-off output with no subscribers keeps the None verdict."""
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    await session.set_output(False)
    session.observe("output_on", False)
    virtual_clock.advance(5)

    fact = session.health(civ_flowing=True)

    assert fact.hidden is None
    assert fact.cause is None


async def test_cause_clears_when_the_radio_reports_on_again(virtual_clock) -> None:
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    session.observe("scope_on", False)
    virtual_clock.advance(5)
    assert session.health(civ_flowing=True).cause == "scope_off"

    session.observe("scope_on", True)
    session.on_frame(_live_scope_frame())

    fact = session.health(civ_flowing=True)
    assert fact.hidden is False
    assert fact.cause is None


async def test_hidden_flag_probe_backs_off_after_read_failure(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    session.on_frame(_live_scope_frame())
    virtual_clock.advance(2)
    calls = 0

    async def read() -> ScopeState:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("CI-V response lost")
        return ScopeState(False, True)

    monkeypatch.setattr(session, "_read", read)

    def link_flowing() -> bool:
        return True

    await session.refresh_hidden_flags(link_flowing=link_flowing, silence_seconds=1)
    assert session.health(civ_flowing=True).flag_readback is None
    assert session.hidden_diagnostics().scope_on is None
    await session.refresh_hidden_flags(link_flowing=link_flowing, silence_seconds=1)
    assert calls == 1

    virtual_clock.advance(1)
    await session.refresh_hidden_flags(link_flowing=link_flowing, silence_seconds=1)
    fact = session.health(civ_flowing=True)
    assert calls == 2
    assert fact.flag_readback == (False, True)
    assert fact.cause == "scope_paused"
    assert writer.writes == []


@pytest.mark.parametrize("seen_frame", [False, True], ids=["unseen-frame", "paused"])
async def test_live_scope_off_keeps_menu_guard_through_reconnect(
    virtual_clock: VirtualClock, seen_frame: bool
) -> None:
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    if seen_frame:
        session.on_frame(_live_scope_frame())
    virtual_clock.advance(2)
    writer.state = ScopeState(False, False)

    await session.refresh_hidden_flags(link_flowing=lambda: True, silence_seconds=1)
    fact = session.health(civ_flowing=True)
    assert fact.flag_readback == (False, False)
    assert fact.cause == ("scope_paused" if seen_frame else "scope_off")

    await session.invalidate(connection_epoch=1)
    # A flag observation during reconnect must not turn into an enable write.
    session.observe("output_on", False)
    await session.set_ready(True)
    await session.reconcile()

    assert writer.writes == []
    assert session.menu_guard_active()
    await session.user_enable()
    assert writer.writes == [("scope_on", True, 0), ("output_on", True, 0)]


# ---------------------------------------------------------------------------
# Session-level: diagnostics evidence (readbacks, frame age, all-zero)
# ---------------------------------------------------------------------------


async def test_hidden_diagnostics_carry_the_evidence(virtual_clock) -> None:
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    session.on_frame(_zero_scope_frame())
    virtual_clock.advance(3)

    diagnostics = session.hidden_diagnostics()

    assert diagnostics == ScopeHiddenDiagnostics(
        scope_on=True,
        output_on=True,
        # A difference of two float clock readings: 3 only up to rounding, and
        # which way it rounds depends on where the clock started.
        seconds_since_frame=pytest.approx(3),
        last_frames_all_zero=True,
    )


async def test_diagnostics_frame_age_is_never_negative(virtual_clock) -> None:
    """A frame stamped mid-write newer than `now` reads 0, not negative."""
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    session.on_frame(_live_scope_frame())

    diagnostics = session.hidden_diagnostics(now=virtual_clock() - 5)

    assert diagnostics.seconds_since_frame == 0


async def test_diagnostics_without_frames_are_absent_evidence(virtual_clock) -> None:
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)

    diagnostics = session.hidden_diagnostics()

    assert diagnostics.seconds_since_frame is None
    assert diagnostics.last_frames_all_zero is None


async def test_all_zero_verdict_follows_only_pixel_bearing_frames(
    virtual_clock,
) -> None:
    """An empty-payload frame is no blank evidence either way."""
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    session.on_frame(_zero_scope_frame())
    session.on_frame(ScopeFrame(0, 0, 14_000_000, 14_350_000, b"", True))
    assert session.hidden_diagnostics().last_frames_all_zero is True
    session.on_frame(_live_scope_frame())
    assert session.hidden_diagnostics().last_frames_all_zero is False


# ---------------------------------------------------------------------------
# Session-level: the operator's explicit enable reads back, then writes OFFs
# ---------------------------------------------------------------------------


async def test_user_enable_writes_only_what_reads_off(virtual_clock) -> None:
    """0x27 0x10 and 0x27 0x11 both read OFF: both get the enable."""
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    # The radio's panel scope and waveform output both read OFF now.
    writer.state = ScopeState(False, False)
    writer.writes.clear()

    state = await session.user_enable()

    assert state == ScopeState(False, False)
    assert writer.writes == [
        ("scope_on", True, 0),
        ("output_on", True, 0),
    ]


async def test_user_enable_skips_what_already_reads_on(virtual_clock) -> None:
    """Panel scope ON, waveform output OFF: only the output is re-sent."""
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    writer.state = ScopeState(True, False)
    writer.writes.clear()

    state = await session.user_enable()

    assert state == ScopeState(True, False)
    assert writer.writes == [("output_on", True, 0)]


async def test_user_enable_writes_nothing_when_both_read_on(virtual_clock) -> None:
    """The menu case: both read ON, so the explicit action stays quiet."""
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    writer.state = ScopeState(True, True)
    writer.writes.clear()

    state = await session.user_enable()

    assert state == ScopeState(True, True)
    assert writer.writes == []


async def test_user_enable_may_write_scope_on_despite_adoption(virtual_clock) -> None:
    """The user's explicit action MAY write scope_on: the radio-is-authority
    adoption (MOR-4385) governs automatic writes, not this one. With no
    active demand and the radio-reported OFF adopted as truth, no automatic
    write ever re-asserts the panel scope — the button does."""
    writer = _Writer()
    session = await _demanded_session(virtual_clock, writer)
    await session.set_output(False)  # the viewing session ends, restore runs
    assert not session.active
    # The radio's panel scope reads OFF now; with no demand the adoption
    # keeps it and no automatic write re-asserts ON.
    session.observe("scope_on", False)
    writer.state = ScopeState(False, True)
    writer.writes.clear()
    await session.reconcile()
    assert writer.writes == []

    await session.user_enable()

    assert writer.writes == [("scope_on", True, 0)]


async def test_user_enable_supersedes_sdk_scope_off_intent(virtual_clock) -> None:
    writer = _Writer(ScopeState(False, False))
    session = ScopeSession(writer.read, writer.write, ready=True, clock=virtual_clock)
    # The public session calls made by enable_scope(output=False).
    await session.set_demand(ScopeDemand(1, 0), owner="sdk")
    await session.configure(scope_on=True)
    await session.set_output(True)

    writer.state = replace(writer.state, scope_on=False)
    session.observe("scope_on", False)
    writer.writes.clear()
    await session.reconcile()
    assert writer.writes == []

    await session.user_enable()

    assert writer.state.scope_on is True
    assert writer.writes == [("scope_on", True, 0)]
    virtual_clock.advance(1)
    await session.reconcile()
    assert writer.state.scope_on is True
    assert writer.writes == [("scope_on", True, 0)]


# ---------------------------------------------------------------------------
# Watchdog level: the published cause, the info log and the breadcrumb,
# over three radio profiles with faked hardware
# ---------------------------------------------------------------------------


@pytest.fixture
async def streaming_scope(virtual_clock: VirtualClock):
    radio = _scope_radio()
    radio.get_scope_session_state.return_value = (True, True)
    session = attach_scope_session(radio, clock=virtual_clock)
    srv = WebServer(radio, WebConfig())
    srv.scope_hub
    await session.set_demand(ScopeDemand(1, 1))
    _feed_scope_health(srv, _live_scope_frame())
    radio.get_scope_session_state.reset_mock()
    radio.scope_writes.clear()
    radio.enable_scope.reset_mock()
    return srv, radio


@pytest.mark.timeout(30)
async def test_monitor_publishes_scope_paused_at_four_seconds(
    virtual_clock: VirtualClock, streaming_scope
) -> None:
    srv, radio = streaming_scope
    radio.get_scope_session_state.return_value = (False, True)

    async def scenario() -> None:
        last_frame = virtual_clock()
        for _ in range(3):
            _fresh_civ(radio, virtual_clock)
            await virtual_clock.elapse(1)
            assert _scope_hidden_verdict(srv) is None
            radio.get_scope_session_state.assert_not_awaited()

        _fresh_civ(radio, virtual_clock)
        await virtual_clock.elapse(1)
        # The one-second tick at t=4 is the first strictly beyond 3 s of silence.
        assert virtual_clock() == last_frame + 4
        health = srv.build_public_state()["radioHealth"]
        assert health["scopeHidden"] is True
        assert health["scopeHiddenCause"] == "scope_paused"
        assert health["scopeFlagReadback"] == {"scopeOn": False, "outputOn": True}
        radio.get_scope_session_state.assert_awaited_once()

        # The full health tick at t=10 must keep the confirmed pause visible.
        _fresh_civ(radio, virtual_clock)
        await virtual_clock.elapse(7)
        assert _scope_hidden_verdict(srv) is True
        assert _scope_hidden_cause(srv) == "scope_paused"
        assert radio.scope_writes == []
        radio.enable_scope.assert_not_awaited()

    await _run_monitor(srv, scenario())


@pytest.mark.timeout(30)
async def test_monitor_does_not_read_flags_while_frames_flow(
    virtual_clock: VirtualClock, streaming_scope
) -> None:
    srv, radio = streaming_scope
    frame = _live_scope_frame()

    async def scenario() -> None:
        start = virtual_clock()
        frames_per_second = 14
        stream_seconds = 60
        _fresh_civ(radio, virtual_clock)
        # 14 frames per second (about 71 ms apart) through all six 10 s health ticks.
        for frame_number in range(1, frames_per_second * stream_seconds + 1):
            frame_at = start + frame_number / frames_per_second
            await virtual_clock.elapse(frame_at - virtual_clock())
            _feed_scope_health(srv, frame)
            _fresh_civ(radio, virtual_clock)
            assert _scope_hidden_verdict(srv) is not True

        last_frame = start + stream_seconds
        assert virtual_clock() == last_frame
        radio.get_scope_session_state.assert_not_awaited()
        assert _scope_hidden_verdict(srv) is False
        assert _scope_hidden_cause(srv) is None
        assert radio.scope_writes == []

        await virtual_clock.elapse(3)
        radio.get_scope_session_state.assert_not_awaited()
        await virtual_clock.elapse_until(
            lambda: radio.get_scope_session_state.await_count,
            limit=1,
            description="first flag read after scope frames stop",
        )
        # With the last frame on t=60, t=64 is the first tick strictly past 3 s.
        assert virtual_clock() == last_frame + 4
        radio.get_scope_session_state.assert_awaited_once()
        assert _scope_hidden_verdict(srv) is False
        assert radio.scope_writes == []

    await _run_monitor(srv, scenario())


@pytest.mark.timeout(30)
async def test_monitor_fast_probe_leaves_both_on_unpublished(
    virtual_clock: VirtualClock, streaming_scope
) -> None:
    srv, radio = streaming_scope

    async def scenario() -> None:
        for _ in range(9):
            _fresh_civ(radio, virtual_clock)
            await virtual_clock.elapse(1)
            assert _scope_hidden_verdict(srv) is None
            assert _scope_hidden_cause(srv) is None
        radio.get_scope_session_state.assert_awaited_once()
        assert "scopeFlagReadback" not in srv.build_public_state()["radioHealth"]

        for _ in range(51):
            _fresh_civ(radio, virtual_clock)
            await virtual_clock.elapse(1)
        assert radio.get_scope_session_state.await_count == 3

    await _run_monitor(srv, scenario())


@pytest.mark.timeout(30)
async def test_monitor_discards_pause_readback_when_a_frame_arrives(
    virtual_clock: VirtualClock, streaming_scope
) -> None:
    srv, radio = streaming_scope

    async def readback_interrupted_by_frame() -> tuple[bool, bool]:
        _feed_scope_health(srv, _live_scope_frame())
        return False, True

    radio.get_scope_session_state.side_effect = readback_interrupted_by_frame

    async def scenario() -> None:
        for _ in range(4):
            _fresh_civ(radio, virtual_clock)
            await virtual_clock.elapse(1)
        radio.get_scope_session_state.assert_awaited_once()
        assert _scope_hidden_verdict(srv) is None
        assert _scope_hidden_cause(srv) is None
        assert radio.scope_writes == []

    await _run_monitor(srv, scenario())


@pytest.mark.timeout(30)
async def test_monitor_publishes_after_unexpected_probe_failure(
    virtual_clock: VirtualClock, caplog: pytest.LogCaptureFixture
) -> None:
    radio = _scope_radio()
    radio.get_scope_session_state.return_value = (True, True)
    session = attach_scope_session(radio, clock=virtual_clock)
    srv = WebServer(radio, WebConfig())
    srv.scope_hub
    interval = srv._scope_health_interval  # noqa: SLF001
    await session.set_demand(ScopeDemand(1, 1))
    _feed_scope_health(srv, _live_scope_frame())
    radio.get_scope_session_state.reset_mock()
    radio.get_scope_session_state.side_effect = [
        RuntimeError("bad probe"),
        (False, True),
    ]

    async def scenario() -> None:
        await virtual_clock.elapse(1.5 * interval)
        _fresh_civ(radio, virtual_clock)
        await virtual_clock.elapse(interval / 2)
        radio.get_scope_session_state.assert_awaited_once()
        warning = next(
            record for record in caplog.records if "probe failed" in record.message
        )
        assert warning.exc_info is not None and warning.exc_info[0] is RuntimeError

        _fresh_civ(radio, virtual_clock)
        await virtual_clock.elapse(interval)
        assert radio.get_scope_session_state.await_count == 2
        health = srv.build_public_state()["radioHealth"]
        assert health["scopeHiddenCause"] == "scope_paused"
        assert health["scopeFlagReadback"] == {"scopeOn": False, "outputOn": True}

    await _run_monitor(srv, scenario())


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("model", "menu_scope_on", "cause"),
    [("IC-705", False, "scope_paused"), ("IC-7610", True, "silent")],
)
async def test_menu_probes_live_flags_and_waits_for_operator_resume(
    virtual_clock: VirtualClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    menu_scope_on: bool,
    cause: str,
) -> None:
    caplog.set_level("INFO", logger="rigplane.web.server")
    radio = _scope_radio()
    radio.profile = resolve_radio_profile(model=model)
    radio.model = radio.profile.model
    radio.get_scope_session_state.return_value = (True, True)
    session = attach_scope_session(radio, clock=virtual_clock)
    srv = WebServer(radio, WebConfig(radio_model=model))
    srv.scope_hub
    interval = srv._scope_health_interval  # noqa: SLF001
    await session.set_demand(ScopeDemand(1, 1))
    _feed_scope_health(srv, _live_scope_frame())
    radio.get_scope_session_state.reset_mock()
    menu_reads: list[float] = []
    visibility: list[tuple[float, object]] = []

    async def menu_readback() -> tuple[bool, bool]:
        menu_reads.append(virtual_clock())
        session.observe("scope_on", menu_scope_on)
        session.observe("output_on", True)
        return menu_scope_on, True

    def record_visibility(observation: Observation) -> None:
        if observation.path == SCOPE_HIDDEN_PATH:
            visibility.append((observation.timestamp_monotonic, observation.value))

    srv.command_state_store.subscribe_observations(record_visibility)
    radio.get_scope_session_state.side_effect = menu_readback
    reconcile = session.reconcile
    guards_at_reconcile: list[bool] = []

    async def record_reconcile() -> None:
        guards_at_reconcile.append(session.menu_guard_active())
        await reconcile()

    monkeypatch.setattr(session, "reconcile", record_reconcile)

    async def tick(*, civ_flowing: bool = True) -> None:
        await virtual_clock.elapse(interval / 2)
        if civ_flowing:
            _fresh_civ(radio, virtual_clock)
        await virtual_clock.elapse(interval / 2)

    async def scenario() -> None:
        start = virtual_clock()
        await tick(civ_flowing=False)
        await tick(civ_flowing=False)
        radio.get_scope_session_state.assert_not_awaited()
        assert session.hidden_diagnostics().scope_on is True

        assert not session.menu_guard_active()
        guards_at_reconcile.clear()
        await tick()
        assert guards_at_reconcile == ([False] if menu_scope_on else [])
        radio.get_scope_session_state.assert_awaited_once()
        if menu_scope_on:
            assert not session.menu_guard_active()
            assert _scope_hidden_verdict(srv) is not True
            writes_before = list(radio.scope_writes)
            enables_before = radio.enable_scope.await_count
            await tick()
            assert guards_at_reconcile == [False]
            assert radio.scope_writes == writes_before
            assert radio.enable_scope.await_count == enables_before

        health = srv.build_public_state()["radioHealth"]
        RadioHealthPublic.model_validate(health)
        assert health["scopeHidden"] is True
        assert health["scopeHiddenCause"] == cause
        assert health["scopeFlagReadback"] == {
            "scopeOn": menu_scope_on,
            "outputOn": True,
        }
        assert f"0x27 0x10={menu_scope_on} 0x27 0x11=True" in caplog.text
        assert session.menu_guard_active()
        assert session.observed == ScopeState(True, True, 0, 0, 1)

        session.observe("output_on", False)
        if not menu_scope_on:
            now = virtual_clock()
            session.on_civ_activity(now - 6, now)
        for _ in range(12):
            await tick()
            assert session.menu_guard_active()
        assert radio.get_scope_session_state.await_count == 3
        assert radio.scope_writes == []

        session.observe("output_on", True)
        if not menu_scope_on:
            frame = _live_scope_frame()
            session.on_frame(frame)
            _scope_frame_sink(radio)(frame)
            assert session.health(civ_flowing=True).hidden is False
            health = srv.build_public_state()["radioHealth"]
            assert health["scopeHidden"] is False
            assert health.get("scopeFlagReadback") is None

            # The frame at t=150 clears the notice and resets the read budget.
            # t=154 is the first tick strictly past 3 s of silence.
            _fresh_civ(radio, virtual_clock)
            await virtual_clock.elapse(3)
            assert radio.get_scope_session_state.await_count == 3
            assert _scope_hidden_verdict(srv) is False
            await virtual_clock.elapse(1)
            assert radio.get_scope_session_state.await_count == 4
            assert _scope_hidden_cause(srv) == "scope_paused"

            for _ in range(60 - 4):
                _fresh_civ(radio, virtual_clock)
                await virtual_clock.elapse(1)
                assert session.menu_guard_active()

            # CI-V resumes after the t=25 tick, so the first read is at t=26.
            # Both silences allow three reads with 10 s and 20 s gaps. The
            # 40 s retry is outside the budget.
            assert menu_reads == [start + t for t in (26, 36, 56, 154, 164, 184)]
            # At the first full health check (t=10), the frame from t=0 is
            # still fresh because its age equals the 10 s window. The next
            # three entries record the pause, the stray frame, and the next pause.
            assert visibility == [
                (start + 10, False),
                (start + 26, True),
                (start + 150, False),
                (start + 154, True),
            ]
            assert virtual_clock() == start + 210
            assert _scope_hidden_cause(srv) == "scope_paused"
            assert radio.scope_writes == []

        ws = _FakeScopeSocket()
        handler = ScopeHandler(ws, srv)  # type: ignore[arg-type]
        await handler._handle_control(json.dumps({"type": "enable"}))  # noqa: SLF001
        expected_writes = [] if menu_scope_on else [("scope_on", True, 0)]
        assert radio.scope_writes == expected_writes
        radio.get_scope_session_state.side_effect = None
        radio.get_scope_session_state.return_value = (True, True)
        _feed_scope_health(srv, _live_scope_frame())
        await tick()
        health = srv.build_public_state()["radioHealth"]
        assert health["scopeHidden"] is False
        assert health["scopeHiddenCause"] is None
        assert health.get("scopeFlagReadback") is None
        assert not session.menu_guard_active()
        assert radio.scope_writes == expected_writes

    await _run_monitor(srv, scenario())


@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", ["IC-705", "IC-7610", "IC-9700"])
async def test_menu_silence_publishes_the_silent_cause(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    model: str,
) -> None:
    """The menu case publishes cause=silent as its own fact, logs the
    readbacks/frame-age/all-zero evidence at info, and leaves a breadcrumb."""
    caplog.set_level("INFO", logger="rigplane.web.server")
    crumbs: list[dict[str, Any]] = []
    breadcrumbs.set_breadcrumb_sink(lambda **kw: crumbs.append(kw))
    radio = _scope_radio()
    radio.model = model
    srv, _, _ = await _virtual_scope_server(monkeypatch, virtual_clock, radio=radio)
    try:

        async def scenario() -> None:
            await _elapse_scope_windows(
                virtual_clock,
                3,
                between=lambda: _fresh_civ(radio, virtual_clock),
            )

        await _run_monitor(srv, scenario())

        assert _scope_hidden_verdict(srv) is True
        assert _scope_hidden_cause(srv) == "silent"
        health = srv.build_public_state()["radioHealth"]
        assert health["scopeHidden"] is True
        assert health["scopeHiddenCause"] == "silent"
        # The flip's info log carries the readbacks and the frame evidence.
        assert "hidden on the radio (menu)" in caplog.text
        assert "0x27 0x10=True 0x27 0x11=True" in caplog.text
        assert "all-zero=None" in caplog.text
        # One breadcrumb for the flip, with the MOR-5640 evidence bundle.
        assert len(crumbs) == 1
        crumb = crumbs[0]
        assert crumb["category"] == "scope.health"
        assert crumb["level"] == "info"
        assert crumb["data"]["cause"] == "silent"
        assert crumb["data"]["scope_on_readback"] is True
        assert crumb["data"]["output_on_readback"] is True
        # No frame ever arrived on this session: both evidences are absent,
        # never fabricated.
        assert crumb["data"]["seconds_since_frame"] is None
        assert crumb["data"]["last_frames_all_zero"] is None
        assert "last frame never seen" in caplog.text
    finally:
        breadcrumbs.set_breadcrumb_sink(None)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", ["IC-705", "IC-7610", "IC-9700"])
async def test_panel_scope_off_publishes_the_scope_off_cause(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    model: str,
) -> None:
    """The radio reports its panel scope OFF (0x27 0x10): the verdict is
    hidden with cause=scope_off — never misread as the menu (silent).

    The radio KEEPS the panel scope off (it refuses the automatic
    re-assert): the verdict names the readback, not a transient.
    """
    caplog.set_level("INFO", logger="rigplane.web.server")
    crumbs: list[dict[str, Any]] = []
    breadcrumbs.set_breadcrumb_sink(lambda **kw: crumbs.append(kw))
    radio = _scope_radio()
    radio.model = model
    srv, _, _ = await _virtual_scope_server(monkeypatch, virtual_clock, radio=radio)
    session = srv._radio_scope_session  # noqa: SLF001
    radio.get_scope_session_state.return_value = (False, True)
    session.observe("scope_on", False)
    _refuse_scope_flag_writes(session, "scope_on")
    try:

        async def scenario() -> None:
            await _elapse_scope_windows(
                virtual_clock,
                2,
                between=lambda: _fresh_civ(radio, virtual_clock),
            )

        await _run_monitor(srv, scenario())

        assert _scope_hidden_verdict(srv) is True
        assert _scope_hidden_cause(srv) == "scope_off"
        assert srv.build_public_state()["radioHealth"]["scopeHiddenCause"] == (
            "scope_off"
        )
        assert "0x27 0x10 reads off" in caplog.text
        assert "hidden on the radio (menu)" not in caplog.text
        # The automatic menu guard stays the silent branch's own: a scope-off
        # verdict never arms it.
        assert not session.menu_guard_active()
        assert len(crumbs) == 1
        assert crumbs[0]["data"]["cause"] == "scope_off"
        assert crumbs[0]["data"]["scope_on_readback"] is False
        assert crumbs[0]["data"]["output_on_readback"] is True
    finally:
        breadcrumbs.set_breadcrumb_sink(None)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", ["IC-705", "IC-7610", "IC-9700"])
async def test_waveform_output_off_publishes_the_output_off_cause(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    model: str,
) -> None:
    """The radio reports its waveform output OFF (0x27 0x11): cause=output_off."""
    caplog.set_level("INFO", logger="rigplane.web.server")
    radio = _scope_radio()
    radio.model = model
    srv, _, _ = await _virtual_scope_server(monkeypatch, virtual_clock, radio=radio)
    session = srv._radio_scope_session  # noqa: SLF001
    radio.get_scope_session_state.return_value = (True, False)
    session.observe("output_on", False)
    _refuse_scope_flag_writes(session, "output_on")

    async def scenario() -> None:
        await _elapse_scope_windows(
            virtual_clock,
            2,
            between=lambda: _fresh_civ(radio, virtual_clock),
        )

    await _run_monitor(srv, scenario())

    assert _scope_hidden_verdict(srv) is True
    assert _scope_hidden_cause(srv) == "output_off"
    assert srv.build_public_state()["radioHealth"]["scopeHiddenCause"] == ("output_off")
    assert "0x27 0x11 reads off" in caplog.text


@pytest.mark.timeout(30)
async def test_all_zero_frames_are_named_in_the_flip_evidence(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The last pixel-bearing frames were all-zero when frames stopped:
    the flip's log and breadcrumb say so."""
    caplog.set_level("INFO", logger="rigplane.web.server")
    crumbs: list[dict[str, Any]] = []
    breadcrumbs.set_breadcrumb_sink(lambda **kw: crumbs.append(kw))
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)
    try:

        async def scenario() -> None:
            # One blank frame, then silence with CI-V still flowing.
            _feed_scope_health(srv, _zero_scope_frame())  # noqa: SLF001
            await _elapse_scope_windows(
                virtual_clock,
                3,
                between=lambda: _fresh_civ(radio, virtual_clock),
            )

        await _run_monitor(srv, scenario())

        assert _scope_hidden_verdict(srv) is True
        assert _scope_hidden_cause(srv) == "silent"
        assert "all-zero=True" in caplog.text
        assert len(crumbs) == 1
        assert crumbs[0]["data"]["last_frames_all_zero"] is True
        assert crumbs[0]["data"]["seconds_since_frame"] is not None
    finally:
        breadcrumbs.set_breadcrumb_sink(None)


@pytest.mark.timeout(30)
async def test_recovery_clears_the_published_cause(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frames return: the verdict clears and the cause leaf clears with it."""
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)

    async def scenario() -> None:
        await _elapse_scope_windows(
            virtual_clock,
            3,
            between=lambda: _fresh_civ(radio, virtual_clock),
        )
        assert _scope_hidden_verdict(srv) is True
        await _elapse_scope_windows(
            virtual_clock,
            2,
            between=lambda: _feed_scope_health(srv, _live_scope_frame()),  # noqa: SLF001
        )

    await _run_monitor(srv, scenario())

    assert _scope_hidden_verdict(srv) is False
    assert _scope_hidden_cause(srv) is None
    health = srv.build_public_state()["radioHealth"]
    assert health["scopeHidden"] is False
    assert health["scopeHiddenCause"] is None


@pytest.mark.timeout(30)
async def test_first_frame_clears_paused_scope_before_next_poll(
    virtual_clock: VirtualClock,
) -> None:
    radio = _scope_radio()
    radio.get_scope_session_state.return_value = (True, True)
    session = attach_scope_session(radio, clock=virtual_clock)
    srv = WebServer(radio, WebConfig())
    srv.scope_hub
    await session.set_demand(ScopeDemand(1, 1))
    interval = srv._scope_health_interval  # noqa: SLF001
    sink = _scope_frame_sink(radio)
    frame = _live_scope_frame()

    async def scenario() -> None:
        await virtual_clock.elapse(interval / 2)
        session.on_frame(frame)
        sink(frame)
        await virtual_clock.elapse(interval / 2)
        assert _scope_hidden_verdict(srv) is False

        radio.get_scope_session_state.return_value = (False, True)
        await virtual_clock.elapse(interval / 2)
        _fresh_civ(radio, virtual_clock)
        await virtual_clock.elapse(interval / 2)
        before = srv.build_public_state()["radioHealth"]
        assert before["scopeHidden"] is True
        assert before["scopeHiddenCause"] == "scope_paused"
        assert before["scopeFlagReadback"] == {"scopeOn": False, "outputOn": True}

        radio.get_scope_session_state.reset_mock()
        radio.scope_writes.clear()
        await virtual_clock.elapse(0.1)
        session.on_frame(frame)
        sink(frame)
        await virtual_clock.elapse(0)

        after = srv.build_public_state()["radioHealth"]
        assert after["scopeHidden"] is False
        assert after["scopeHiddenCause"] is None
        assert "scopeFlagReadback" not in after
        assert radio.scope_writes == []
        radio.get_scope_session_state.assert_not_awaited()

    await _run_monitor(srv, scenario())


async def test_failing_scope_clear_check_still_delivers_the_frame(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)
    session = radio.scope_session()
    subscription = await srv.scope_hub.subscribe(ScopeTarget("radio", 0))
    try:
        srv._publish_scope_hidden(  # noqa: SLF001
            True, now=virtual_clock(), cause="scope_paused"
        )
        health = Mock(side_effect=RuntimeError("scope health unavailable"))
        monkeypatch.setattr(session, "health", health)
        with caplog.at_level("WARNING", logger="rigplane.web.server"):
            frame = _live_scope_frame()
            session.on_frame(frame)
            _scope_frame_sink(radio)(frame)

        delivered = await asyncio.wait_for(subscription.receive(), timeout=2)
        assert delivered.frame.pixels == frame.pixels
        health.assert_called_once()
        assert ("rigplane.web.server", logging.WARNING, "scope clear check failed") in (
            caplog.record_tuples
        )
        assert _scope_hidden_verdict(srv) is True
        assert _scope_hidden_cause(srv) == "scope_paused"
    finally:
        await subscription.close()


async def test_visible_scope_frames_skip_the_clear_health_check(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)
    session = radio.scope_session()
    health = Mock(wraps=session.health)
    monkeypatch.setattr(session, "health", health)
    sink = _scope_frame_sink(radio)
    frame = _live_scope_frame()
    monkeypatch.setattr(srv, "_broadcast_state_update", Mock())

    srv._publish_scope_hidden(False, now=virtual_clock())  # noqa: SLF001
    for _ in range(3):
        session.on_frame(frame)
        sink(frame)
    await virtual_clock.elapse(0)
    health.assert_not_called()

    srv._publish_scope_hidden(True, now=virtual_clock())  # noqa: SLF001
    session.on_frame(frame)
    sink(frame)
    await virtual_clock.elapse(0)
    health.assert_called_once()


async def test_frame_does_not_publish_a_still_hidden_verdict(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)
    session = radio.scope_session()
    sink = _scope_frame_sink(radio)
    srv._publish_scope_hidden(True, now=virtual_clock(), cause="silent")  # noqa: SLF001
    health = Mock(return_value=ScopeSessionHealth(True, None, False, "silent"))
    publish = Mock(wraps=srv._publish_scope_hidden)  # noqa: SLF001
    monkeypatch.setattr(session, "health", health)
    monkeypatch.setattr(srv, "_publish_scope_hidden", publish)

    frame = _live_scope_frame()
    session.on_frame(frame)
    sink(frame)
    await virtual_clock.elapse(0)

    health.assert_called_once()
    publish.assert_not_called()
    assert _scope_hidden_verdict(srv) is True
    assert _scope_hidden_cause(srv) == "silent"


# ---------------------------------------------------------------------------
# The scope WebSocket ``enable`` control message (the user button)
# ---------------------------------------------------------------------------


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("cause", "scope_on", "output_on", "reply_name"),
    [
        ("scope_off", False, False, "result"),
        ("output_off", True, False, "output_off"),
    ],
)
async def test_enable_over_real_scope_websocket_restores_panorama_frames(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
    scope_on: bool,
    output_on: bool,
    reply_name: str,
) -> None:
    """Capture OFF/recovery control deltas alongside the real scope enable.

    Regenerate the visibility documents with
    ``RIGPLANE_UPDATE_SCOPE_HIDDEN_CAUSE_WIRE=1``. The mounted panel replays
    the same visibility operations, with delivery counters pinned to 100/101.
    """
    from rigplane.web import server as server_module

    # Use the shared clock view for the broadcast throttle, and keep sleeps
    # on the installed virtual loop so only elapse() advances monitor time.
    virtual_clock.scope_to(monkeypatch, server_module)
    monkeypatch.setattr(server_module, "asyncio", asyncio)
    documents = json.loads(ENABLE_GOLDEN.read_text())
    radio = _e2e_scope_radio()
    radio.get_scope_session_state.return_value = (True, True)
    session = attach_scope_session(
        radio,
        initial=ScopeState(True, True),
        clock=virtual_clock,
        disable_grace_seconds=0,
    )
    hardware_write = session._write  # noqa: SLF001
    server = WebServer(
        radio,
        WebConfig(host="127.0.0.1", port=0, keepalive_interval=9999.0),
    )
    interval = server._scope_health_interval  # noqa: SLF001
    received: list[dict[str, Any]] = []
    collector: asyncio.Task[None] | None = None

    async def collect_control(control: aiohttp.ClientWebSocketResponse) -> None:
        async for message in control:
            assert message.type is aiohttp.WSMsgType.TEXT
            event = json.loads(message.data)
            if event.get("type") == "state_update":
                received.append(event["data"])

    async def visibility(hidden: bool, wanted: str | None, after: int) -> int:
        def matches(document: dict[str, Any]) -> bool:
            operations = document.get("set", [])
            return [["radioHealth", "scopeHidden"], hidden] in operations and [
                ["radioHealth", "scopeHiddenCause"],
                wanted,
            ] in operations

        await await_until(
            lambda: any(matches(document) for document in received[after:]),
            timeout=5.0,
            description=f"scope visibility {hidden}/{wanted} on the control socket",
        )
        return next(
            index for index in range(after, len(received)) if matches(received[index])
        )

    try:
        await server.start()
        host, port = _addr(server)
        async with aiohttp.ClientSession() as client:
            async with (
                client.ws_connect(f"http://{host}:{port}/api/v1/scope") as ws,
                client.ws_connect(
                    f"http://{host}:{port}/api/v1/ws?state_delta=2"
                ) as control,
            ):
                collector = asyncio.create_task(collect_control(control))
                await await_until(
                    lambda: any(doc["type"] == "full" for doc in received),
                    timeout=5.0,
                    description="the control client's initial full state",
                )

                async def receive_scope() -> aiohttp.WSMessage:
                    receiving = asyncio.create_task(ws.receive())
                    try:
                        await await_until(
                            receiving.done,
                            description="a message over the real scope WebSocket",
                        )
                        return await receiving
                    finally:
                        receiving.cancel()
                        await asyncio.gather(receiving, return_exceptions=True)

                await ws.send_str(
                    encode_scope_subscription(
                        Subscription("radio", 0, View(14_000_000, 14_350_000), 475, 30)
                    )
                )
                grant = decode_scope_granted((await receive_scope()).data)
                assert (grant.source_id, grant.receiver) == ("radio", 0)
                radio.scope_writes.clear()
                radio.enable_scope.reset_mock()

                # Hardware reports OFF after subscription and refuses automatic
                # reasserts until the operator explicitly asks to enable it.
                radio.get_scope_session_state.return_value = (scope_on, output_on)
                session.observe("scope_on", scope_on)
                session.observe("output_on", output_on)
                off_flags = [
                    name
                    for name, on in (("scope_on", scope_on), ("output_on", output_on))
                    if not on
                ]
                _refuse_scope_flag_writes(session, *off_flags)
                await virtual_clock.elapse(interval + 0.1)
                hidden_index = await visibility(True, cause, 0)
                session._write = hardware_write  # noqa: SLF001
                await ws.send_str("{}")
                error = json.loads((await receive_scope()).data)
                assert error["type"] == "error"
                assert error["message"]
                assert radio.scope_writes == []
                assert radio.enable_scope.await_count == 0

                await ws.send_str(json.dumps(documents["request"]))
                reply = await receive_scope()
                assert reply.type is aiohttp.WSMsgType.TEXT
                assert reply.data == json.dumps(
                    documents[reply_name], separators=(",", ":")
                )
                result = decode_scope_enable_result(reply.data)
                assert (result.scope_on, result.output_on, result.enabled) == (
                    scope_on,
                    output_on,
                    True,
                )
                expected_writes = [
                    (name, True, 0)
                    for name, on in (("scope_on", scope_on), ("output_on", output_on))
                    if not on
                ]
                assert radio.scope_writes == expected_writes
                radio.enable_scope.assert_awaited_once_with(policy="fast")

                # Hardware resumes its waveform after the enable writes.
                radio.get_scope_session_state.return_value = (True, True)
                await ws.send_str(json.dumps({**documents["request"], "future": 1}))
                assert (
                    json.loads((await receive_scope()).data) == documents["already_on"]
                )
                assert radio.scope_writes == expected_writes
                radio.enable_scope.assert_awaited_once_with(policy="fast")
                live = _producer_live_frame()
                session.on_frame(live)
                _scope_frame_sink(radio)(live)
                while True:
                    message = await receive_scope()
                    if message.type is aiohttp.WSMsgType.TEXT:
                        decode_scope_granted(message.data)
                        continue
                    assert message.type is aiohttp.WSMsgType.BINARY
                    frame = decode_scope_frame_v2(message.data)
                    break
                assert (frame.source, frame.source_id, frame.receiver) == (
                    "radio",
                    "radio",
                    0,
                )
                assert frame.pixels is not None and any(frame.pixels)
                assert frame.width == min(grant.width, len(live.pixels))
                assert len(frame.pixels) == frame.width
                assert not frame.out_of_range
                await virtual_clock.elapse(interval)
                recovered_index = await visibility(False, None, hidden_index + 1)
                delivered = {
                    "hidden": _visibility_document(received[hidden_index], 100),
                    "recovered": _visibility_document(received[recovered_index], 101),
                }
    finally:
        session._write = hardware_write  # noqa: SLF001
        if collector is not None:
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)
        await server.stop()

    golden = ENABLE_GOLDEN.parent / f"{cause.replace('_', '-')}-state.json"
    encoded = json.dumps(delivered, indent=2, sort_keys=True) + "\n"
    if os.environ.get(UPDATE_STATE_GOLDENS) == "1":
        golden.write_text(encoded)
    else:
        assert golden.read_text() == encoded


class _FakeScopeSocket:
    """The Connection stand-in the ScopeHandler answers on."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


async def test_enable_message_writes_only_the_off_readbacks(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The button reads 0x27 0x10/0x11 and re-sends only what reads OFF."""
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)
    radio.get_scope_session_state.return_value = (False, True)
    radio.enable_scope.reset_mock()
    ws = _FakeScopeSocket()
    handler = ScopeHandler(ws, srv)  # type: ignore[arg-type]
    documents = json.loads(ENABLE_GOLDEN.read_text())

    await handler._handle_control(json.dumps(documents["request"]))  # noqa: SLF001

    writes = radio.scope_writes
    assert ("scope_on", True, 0) in writes
    assert ("output_on", True, 0) not in writes
    # The output re-enable would ride the fake's radio.enable_scope; the
    # panel scope read ON, so no enable reaches the radio at all here.
    assert radio.enable_scope.await_count == 0
    assert ws.sent == [documents["scope_off"]]


async def test_enable_message_is_quiet_when_both_read_on(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The menu case: both read ON — the explicit action writes nothing."""
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)
    radio.get_scope_session_state.return_value = (True, True)
    radio.enable_scope.reset_mock()
    ws = _FakeScopeSocket()
    handler = ScopeHandler(ws, srv)  # type: ignore[arg-type]
    documents = json.loads(ENABLE_GOLDEN.read_text())

    await handler._handle_control(json.dumps(documents["request"]))  # noqa: SLF001

    assert radio.scope_writes == []
    assert radio.enable_scope.await_count == 0
    assert ws.sent == [documents["already_on"]]


async def test_enable_message_enables_both_when_both_read_off(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Panel scope and waveform output both OFF: both are re-sent, and the
    waveform re-enable reaches the radio through the same write path a
    deliberate viewer enable uses."""
    srv, radio, _ = await _virtual_scope_server(monkeypatch, virtual_clock)
    radio.get_scope_session_state.return_value = (False, False)
    radio.enable_scope.reset_mock()
    ws = _FakeScopeSocket()
    handler = ScopeHandler(ws, srv)  # type: ignore[arg-type]
    documents = json.loads(ENABLE_GOLDEN.read_text())

    await handler._handle_control(json.dumps(documents["request"]))  # noqa: SLF001

    assert ("scope_on", True, 0) in radio.scope_writes
    assert ("output_on", True, 0) in radio.scope_writes
    assert radio.enable_scope.await_count == 1
    assert ws.sent == [documents["result"]]

"""MOR-4995 part (a): the start-up gate counts only real reads.

Cases, all on the repo's fake gate clock (no real sleeps):

* USB without an initial fetch gets the full budget of real sends;
* LAN whose fetch really sent the main-frequency read keeps the ``+1``;
* a fetch that ran but did NOT send that read gets no ``+1``;
* both silent still aborts with the existing reason;
* the fetch signal itself is set only by a really-sent frequency read;
* gate reads get the wider answer window only while the gate is open;
* ``_startup_gate_open`` is True during the wait and False after normal
  close, silent release, abort and cancellation (real ``RadioPoller``);
* no silent release before the budget is spent (recovered link-down,
  zero failed reads).

Profiles are the real shipped ones (IC-705, IC-9700, IC-7300, plus the
non-Icom FTX-1).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from rigplane.core.acquisition_scheduler import (
    AcquisitionPriority,
    AcquisitionRequest,
    AcquisitionScheduler,
    DeclaredCommandDefect,
)
from rigplane.core.state_acquisition_policy import (
    AcquisitionPolicy,
    FieldCapability,
    RadioAcquisitionProfile,
)
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.profiles import resolve_radio_profile
from rigplane.radio_state import RadioState
from rigplane.startup_abort import StartupAbortReason
from rigplane.runtime import _state_queries as state_queries_module
from rigplane.runtime._state_queries import (
    acquisition_query_resolver_for_profile,
    wire_parts_for_query,
)
from rigplane.runtime.radio_initial_state import fetch_initial_state
from rigplane.web import web_startup
from rigplane.web.radio_poller import (
    _ACQUISITION_ANSWER_WINDOW_SECONDS,
    _STARTUP_GATE_ANSWER_WINDOW_SECONDS,
    RadioPoller,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import _await_initial_state_acquisition

FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
MODE = FieldPath.active("main", "freq_mode", "mode")
MODELS = ["IC-705", "IC-9700", "IC-7300", "FTX-1"]
_REAL_SLEEP = asyncio.sleep


def _source() -> SourceMetadata:
    return SourceMetadata(source="poll_response", provider="test_provider")


def _observation(path: FieldPath, value: object, *, at: float) -> Observation:
    return Observation(path=path, value=value, timestamp_monotonic=at, source=_source())


def _critical_profile() -> RadioAcquisitionProfile:
    return RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(FieldCapability(path=FREQ, polling=True),),
        field_policies={
            FREQ: AcquisitionPolicy(cadence_seconds=1.0, freshness_ttl_seconds=15.0)
        },
    )


class _GateClock:
    def __init__(self, *, stop_at: float) -> None:
        self.now = 0.0
        self._stop_at = stop_at
        self.on_tick: Callable[[float], None] | None = None

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay
        if self.on_tick is not None:
            self.on_tick(self.now)
        if self.now >= self._stop_at:
            raise _GateWindowClosed
        await _REAL_SLEEP(0)


class _GateWindowClosed(Exception):
    pass


@contextmanager
def _fake_gate_clock(clock: _GateClock) -> Iterator[None]:
    with (
        patch.object(web_startup, "time", SimpleNamespace(monotonic=clock.monotonic)),
        patch.object(web_startup, "asyncio", SimpleNamespace(sleep=clock.sleep)),
    ):
        yield


class _GateRadio:
    backend_id = "icom_civ"
    model = "FAKE-CIV"
    capabilities: set[str] = set()
    connected = control_connected = radio_ready = True

    def __init__(
        self,
        scheduler: AcquisitionScheduler,
        profile: Any,
        *,
        fetched: bool,
        freq_read_sent: bool | None = None,
    ) -> None:
        self.radio_state = RadioState()
        self._acquisition_scheduler = scheduler
        self._profile = profile
        self._initial_state_fetched = fetched
        # The gate reads this signal, never _initial_state_fetched.
        self._initial_main_freq_read_sent = (
            fetched if freq_read_sent is None else freq_read_sent
        )
        self._INITIAL_STATE_GAP_SERIAL = 0.125
        self._INITIAL_STATE_GAP_LAN = 0.125
        self.conn_state: Any = "connected"
        self._civ_link_down_ever_declared = False

    def supports_command(self, _command: str) -> bool:
        return False


def _gate_server(
    model: str,
    *,
    fetched: bool,
    freq_read_sent: bool | None = None,
    profile: Any = None,
) -> tuple[WebServer, AcquisitionScheduler]:
    scheduler = AcquisitionScheduler(profile=_critical_profile())
    radio_profile = (
        profile if profile is not None else resolve_radio_profile(model=model)
    )
    radio = _GateRadio(
        scheduler, radio_profile, fetched=fetched, freq_read_sent=freq_read_sent
    )
    server = WebServer(
        radio,
        WebConfig(host="127.0.0.1", port=0, discovery=False, await_initial_state=True),
    )
    radio._acquisition_scheduler = scheduler
    return server, scheduler


def _record_timeout(scheduler: AcquisitionScheduler, now: float) -> None:
    scheduler.ensure_fresh(
        (FREQ,),
        max_age=1e-9,
        priority=AcquisitionPriority.BACKGROUND,
        reason="startup-gate",
    )
    for request in scheduler.pending_requests():
        scheduler.record_acquisition_failure(
            request,
            reason="acquisition_request_timeout",
            failed_paths=request.paths,
            now=now,
            link_healthy=False,
        )


def _real_poller(server: WebServer) -> RadioPoller:
    from rigplane.runtime.radio import IcomRadio
    from rigplane.web.radio_poller import CommandQueue

    radio = IcomRadio("192.168.1.100", model="IC-7300")
    poller = RadioPoller(radio, CommandQueue(), radio_state=radio.radio_state)
    server._radio_poller = poller
    return poller


@pytest.mark.asyncio
async def test_mode_naks_prevent_silent_release_after_frequency_timeouts() -> None:
    """A real CI-V refusal producer must beat the earlier frequency blocker."""
    from rigplane.core.civ import CivEvent, CivEventType, CivFrame
    from rigplane.runtime._state_queries import read_identity_for_query
    from rigplane.runtime.radio import IcomRadio

    radio = IcomRadio("192.168.1.100", model="IC-7300")
    server = WebServer(radio, WebConfig(await_initial_state=True))
    scheduler = AcquisitionScheduler(
        profile=RadioAcquisitionProfile(
            provider="icom_civ",
            capabilities=tuple(
                FieldCapability(path=p, polling=True) for p in (FREQ, MODE)
            ),
            field_policies={
                p: AcquisitionPolicy(cadence_seconds=1.0) for p in (FREQ, MODE)
            },
        )
    )
    radio._acquisition_scheduler = scheduler
    radio._civ_link_down_ever_declared = True
    radio._initial_main_freq_read_sent = False
    resolve = acquisition_query_resolver_for_profile(radio._profile)
    query = resolve(MODE)
    assert query is not None
    key = read_identity_for_query(query, 0, radio._profile.supports_cmd29)
    assert key is not None
    tracker = radio._civ_request_tracker

    def tick(now: float) -> None:
        _record_timeout(scheduler, now)
        token = tracker.register_ack(wait=False, response_key=key, refused_read=key)
        tracker.mark_sent(now, token=token)
        assert tracker.resolve(
            CivEvent(
                type=CivEventType.NAK,
                frame=CivFrame(to_addr=0xE0, from_addr=0x94, command=0xFA),
            )
        )
        radio._civ_runtime._record_refused_reads()

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = tick
    with _fake_gate_clock(clock), pytest.raises(RuntimeError) as caught:
        await _await_initial_state_acquisition(server, sweep=False)
    assert scheduler.consecutive_request_timeouts(FREQ) == 3
    assert scheduler.consecutive_refusals(MODE) == 3
    assert caught.value.critical_read.path == str(MODE)
    assert caught.value.critical_read.outcome == "refused"
    assert not server._served_with_silent_link


# ---------------------------------------------------------------------------
# Gate attempts: only real sends count unless the fetch sent the freq read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.asyncio
async def test_usb_without_initial_fetch_gets_the_full_real_budget(model: str) -> None:
    """Two timed-out real sends must not abort when no fetch ran."""

    server, scheduler = _gate_server(model, fetched=False)
    ticks = {"count": 0}

    def _tick(now: float) -> None:
        ticks["count"] += 1
        if ticks["count"] <= 2:
            _record_timeout(scheduler, now)
        else:
            server.command_state_store.apply(_observation(FREQ, 14_074_000, at=now))

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = _tick
    with _fake_gate_clock(clock):
        await _await_initial_state_acquisition(server, sweep=True)

    assert scheduler.consecutive_request_timeouts(FREQ) == 2
    assert scheduler.startup_defect is None


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.asyncio
async def test_lan_with_initial_fetch_keeps_the_plus_one(model: str) -> None:
    """With the fetch's freq read counted, the fourth real timeout exhausts the extension."""

    server, scheduler = _gate_server(model, fetched=True)
    clock = _GateClock(stop_at=30.0)
    clock.on_tick = lambda now: _record_timeout(scheduler, now)

    with _fake_gate_clock(clock), pytest.raises(RuntimeError) as caught:
        await _await_initial_state_acquisition(server, sweep=True)

    assert scheduler.consecutive_request_timeouts(FREQ) == 4
    assert "still unanswered after 5 read attempts" in str(caught.value)
    assert f"the radio did not answer {FREQ}" in str(caught.value)
    assert "[reason=critical_path_unanswered]" in str(caught.value)


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.asyncio
async def test_fetch_that_did_not_send_the_freq_read_gets_no_plus_one(
    model: str,
) -> None:
    """The fetch ran (_initial_state_fetched) but sent no freq read.

    Two timed-out real sends must not abort: counting the fetch here
    would reach the budget one real send early.
    """

    server, scheduler = _gate_server(model, fetched=True, freq_read_sent=False)
    assert server._radio._initial_state_fetched is True  # type: ignore[attr-defined]
    ticks = {"count": 0}

    def _tick(now: float) -> None:
        ticks["count"] += 1
        if ticks["count"] <= 2:
            _record_timeout(scheduler, now)
        else:
            server.command_state_store.apply(_observation(FREQ, 14_074_000, at=now))

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = _tick
    with _fake_gate_clock(clock):
        await _await_initial_state_acquisition(server, sweep=True)

    assert scheduler.consecutive_request_timeouts(FREQ) == 2
    assert scheduler.startup_defect is None


@pytest.mark.asyncio
async def test_both_silent_still_aborts_with_the_existing_reason() -> None:
    server, scheduler = _gate_server("IC-9700", fetched=False)
    clock = _GateClock(stop_at=30.0)
    clock.on_tick = lambda now: _record_timeout(scheduler, now)

    with _fake_gate_clock(clock), pytest.raises(RuntimeError) as caught:
        await _await_initial_state_acquisition(server, sweep=True)

    message = str(caught.value)
    assert "receiver.main.active.freq_mode.freq_hz" in message
    assert "still unanswered after 5 read attempts" in message
    assert f"the radio did not answer {FREQ}" in message
    assert "[reason=critical_path_unanswered]" in message
    assert scheduler.consecutive_request_timeouts(FREQ) == 5
    assert scheduler.startup_defect is not None


# ---------------------------------------------------------------------------
# The bounded extension of the initial read budget
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_answer_preserves_the_noncritical_deadline() -> None:
    server, _ = _gate_server("IC-7300", fetched=False)
    optional = FieldPath.global_("slow_state", "af_level")
    scheduler = AcquisitionScheduler(
        profile=RadioAcquisitionProfile(
            provider="test_provider",
            capabilities=(
                FieldCapability(path=FREQ, polling=True),
                FieldCapability(path=optional, polling=True),
            ),
            field_policies={
                FREQ: AcquisitionPolicy(cadence_seconds=1.0),
                optional: AcquisitionPolicy(cadence_seconds=1.0),
            },
        )
    )
    server._radio._acquisition_scheduler = scheduler
    ticks = 0
    previous = 0.0

    def tick(now: float) -> None:
        nonlocal ticks, previous
        assert now > previous, "an answered retry must not leave a zero-sleep loop"
        previous = now
        ticks += 1
        if ticks <= 3:
            _record_timeout(scheduler, now)
        elif ticks == 4:
            assert scheduler.startup_read_retry_pending(FREQ)
            server.command_state_store.apply(_observation(FREQ, 14_074_000, at=now))
        else:
            assert not scheduler.startup_read_retry_pending(FREQ)

    clock = _GateClock(stop_at=12.0)
    clock.on_tick = tick
    with _fake_gate_clock(clock):
        await _await_initial_state_acquisition(server, sweep=True)
    assert 10.0 <= clock.now < 11.0
    assert scheduler.startup_defect is None
    assert optional not in web_startup._observed_paths(server, scheduler)


@pytest.mark.asyncio
async def test_startup_retry_cap_aborts_without_fabricating_extra_attempts() -> None:
    server, scheduler = _gate_server("IC-7300", fetched=False)
    ticks = 0
    retry_started = 0.0

    def tick(now: float) -> None:
        nonlocal ticks, retry_started
        ticks += 1
        if ticks <= 3:
            _record_timeout(scheduler, now)
            retry_started = now

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = tick
    with _fake_gate_clock(clock), pytest.raises(RuntimeError) as caught:
        await _await_initial_state_acquisition(server, sweep=True)

    failure = caught.value.critical_read
    assert failure.attempts == 3
    assert failure.elapsed_seconds == pytest.approx(retry_started + 10.0)
    assert failure.outcome == "unanswered"
    assert not scheduler.startup_read_retry_pending(FREQ)
    assert FREQ not in web_startup._observed_paths(server, scheduler)


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.asyncio
async def test_startup_retry_requires_an_observation_and_does_not_extend_refusal(
    refused: bool,
) -> None:
    server, scheduler = _gate_server("IC-7300", fetched=False)
    ticks = 0

    def tick(now: float) -> None:
        nonlocal ticks
        ticks += 1
        if ticks <= 3:
            _record_timeout(scheduler, now)
            assert FREQ not in web_startup._observed_paths(server, scheduler)
        elif refused:
            scheduler.record_read_refusal((FREQ,), now=now)
        else:
            server.command_state_store.apply(_observation(FREQ, 14_074_000, at=now))

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = tick
    with _fake_gate_clock(clock):
        if refused:
            with pytest.raises(RuntimeError) as caught:
                await _await_initial_state_acquisition(server, sweep=True)
            assert caught.value.critical_read.outcome == "refused"
            assert ticks == 4
        else:
            await _await_initial_state_acquisition(server, sweep=True)
            assert FREQ in web_startup._observed_paths(server, scheduler)
            assert scheduler.startup_defect is None
    assert not scheduler.startup_read_retry_pending(FREQ)


# ---------------------------------------------------------------------------
# The fetch signal: set only by a really-sent main-frequency read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("late_answer", [False, True])
@pytest.mark.parametrize("link_down", [False, True])
@pytest.mark.parametrize("timeouts", [False, True])
@pytest.mark.asyncio
async def test_nak_on_budget_pass_precedes_extension_and_silent_release(
    link_down: bool,
    late_answer: bool,
    timeouts: bool,
) -> None:
    server, scheduler = _gate_server("IC-7300", fetched=False)
    server._radio._civ_link_down_ever_declared = link_down
    ticks = 0

    def tick(now: float) -> None:
        nonlocal ticks
        ticks += 1
        if timeouts:
            _record_timeout(scheduler, now)
        else:
            scheduler.record_read_refusal((FREQ,), now=now)
        if ticks == 3:
            assert not scheduler.startup_read_retry_pending(FREQ)
            if timeouts:
                scheduler.record_read_refusal((FREQ,), now=now)
            if late_answer:
                scheduler.end_refusals((FREQ,))
                server.command_state_store.apply(_observation(FREQ, 14_074_000, at=now))

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = tick
    with _fake_gate_clock(clock), pytest.raises(RuntimeError) as caught:
        await _await_initial_state_acquisition(server, sweep=True)
    assert caught.value.critical_read.outcome == "refused"
    assert caught.value.critical_read.command == web_startup._startup_path_command(
        server, FREQ
    )
    assert ticks == 3
    assert not server._served_with_silent_link


@pytest.mark.parametrize("answer_offset", [-0.001, 0.0, 0.001])
@pytest.mark.asyncio
async def test_retry_answer_uses_reception_deadline_even_when_gate_wakes_late(
    answer_offset: float,
) -> None:
    server, scheduler = _gate_server("IC-7300", fetched=False)
    ticks = 0
    deadline = 0.0
    clock = _GateClock(stop_at=30.0)

    def tick(now: float) -> None:
        nonlocal ticks, deadline
        ticks += 1
        if ticks <= 3:
            _record_timeout(scheduler, now)
            deadline = now + 10.0
            return
        assert scheduler.startup_read_retry_pending(FREQ)
        assert not scheduler.declared_read_deferred((FREQ,), now=deadline - 0.001)
        assert scheduler.declared_read_deferred((FREQ,), now=deadline)
        clock.now = deadline + 0.01
        scheduler.end_refusals((FREQ,))
        server.command_state_store.apply(
            _observation(FREQ, 14_074_000, at=deadline + answer_offset)
        )

    clock.on_tick = tick
    with _fake_gate_clock(clock):
        if answer_offset < 0:
            await _await_initial_state_acquisition(server, sweep=True)
            assert scheduler.startup_defect is None
        else:
            with pytest.raises(RuntimeError) as caught:
                await _await_initial_state_acquisition(server, sweep=True)
            assert caught.value.critical_read.outcome == "unanswered"
            assert caught.value.critical_read.attempts == 3
    assert ticks == 4
    assert server.command_state_store.snapshot().fields


@pytest.mark.parametrize("command", ["FA;", "f"])
@pytest.mark.parametrize("track_initial_reads", [False, True])
@pytest.mark.asyncio
async def test_lane_timeout_retains_producer_evidence_and_inflight_attempt(
    command: str,
    track_initial_reads: bool,
) -> None:
    server, scheduler = _gate_server("IC-7300", fetched=False)
    ticks = 0

    def tick(now: float) -> None:
        nonlocal ticks
        ticks += 1
        if ticks == 4 or (track_initial_reads and ticks <= 3):
            scheduler.record_declared_read_dispatch((FREQ,))
        if ticks == 3:
            scheduler.record_declared_read_failure(
                DeclaredCommandDefect(
                    label="freq",
                    paths=(FREQ,),
                    command=command,
                    frame="",
                    detail="declared frequency read timed out",
                ),
                reason="timeout",
                now=now,
            )

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = tick
    with _fake_gate_clock(clock), pytest.raises(RuntimeError) as caught:
        await _await_initial_state_acquisition(server, sweep=True)
    defect = scheduler.startup_defect
    assert defect is not None
    assert defect.reason_code is StartupAbortReason.DECLARED_READ_TIMEOUT
    assert caught.value.critical_read.command == command
    assert caught.value.critical_read.attempts == 4
    assert caught.value.critical_read.outcome == "unanswered"


class _FetchRadio:
    """The surface ``fetch_initial_state`` reads, with a recording send."""

    def __init__(self, profile: Any, *, fail_freq: bool = False) -> None:
        self._profile = profile
        self.capabilities: set[str] = set()
        self._INITIAL_STATE_GAP_SERIAL = 0.0
        self._INITIAL_STATE_GAP_LAN = 0.0
        self._initial_state_fetched = False
        self._initial_main_freq_read_sent = False
        self._state_store = StateStore()
        self.radio_state = SimpleNamespace(scope_controls=SimpleNamespace(receiver=0))
        self.sent: list[tuple[int, int | None, bytes]] = []
        self._fail_freq = fail_freq
        resolve = acquisition_query_resolver_for_profile(profile)
        freq_query = resolve(FREQ)
        assert freq_query is not None
        self._freq_wire = wire_parts_for_query(freq_query, 0)

    async def send_civ(
        self,
        command: int,
        sub: int | None = None,
        data: bytes | None = None,
        *,
        wait_response: bool = True,
        priority: object = None,
        wait_dispatch: bool = True,
    ) -> None:
        wire = (command, sub, b"" if data is None else data)
        self.sent.append(wire)
        if self._fail_freq and wire == self._freq_wire:
            raise OSError("send failed")


async def _run_fetch(
    *,
    include_freq: bool,
    fail_freq: bool = False,
    preset_freq_read_sent: bool = False,
    freq_as_availability_source: bool = False,
) -> _FetchRadio:
    profile = resolve_radio_profile(model="IC-7300")
    resolve = acquisition_query_resolver_for_profile(profile)
    freq_query, mode_query = resolve(FREQ), resolve(MODE)
    assert freq_query is not None and mode_query is not None
    queries = [freq_query, mode_query] if include_freq else [mode_query]
    sources = [freq_query] if freq_as_availability_source else []
    radio = _FetchRadio(profile, fail_freq=fail_freq)
    radio._initial_main_freq_read_sent = preset_freq_read_sent
    with (
        patch.object(state_queries_module, "build_state_queries", return_value=queries),
        patch.object(
            state_queries_module, "availability_source_queries", return_value=sources
        ),
    ):
        await fetch_initial_state(radio)  # type: ignore[arg-type]
    return radio


@pytest.mark.asyncio
async def test_fetch_marks_the_signal_only_when_the_freq_read_is_sent() -> None:
    radio = await _run_fetch(include_freq=True)
    assert radio._initial_state_fetched is True
    assert radio._initial_main_freq_read_sent is True


@pytest.mark.asyncio
async def test_fetch_withheld_freq_read_sets_no_signal() -> None:
    radio = await _run_fetch(include_freq=False)
    assert radio._initial_state_fetched is True
    assert radio._initial_main_freq_read_sent is False


@pytest.mark.asyncio
async def test_fetch_failed_freq_send_sets_no_signal() -> None:
    radio = await _run_fetch(include_freq=True, fail_freq=True)
    assert radio._initial_state_fetched is True
    assert radio._initial_main_freq_read_sent is False


@pytest.mark.asyncio
async def test_fetch_resets_a_preset_freq_signal_when_no_freq_read_is_sent() -> None:
    radio = await _run_fetch(include_freq=False, preset_freq_read_sent=True)
    assert radio._initial_state_fetched is True
    assert radio._initial_main_freq_read_sent is False


@pytest.mark.asyncio
async def test_fetch_answered_availability_source_sets_the_signal() -> None:
    # Kept, not deleted: the branch is the generic profile mechanism —
    # a profile may declare an available_when clause on main freq_hz
    # (shipped: rigs/ftx1.toml on receiver.main.operator_controls.att),
    # which makes the freq read an awaited availability source. That
    # read was really sent, so it must count as the gate's +1 exactly
    # like a sweep send; deleting the branch would lose the +1 for any
    # profile that gains such a clause.
    radio = await _run_fetch(include_freq=True, freq_as_availability_source=True)
    assert radio._initial_state_fetched is True
    assert radio._initial_main_freq_read_sent is True
    assert radio.sent.count(radio._freq_wire) == 1


# ---------------------------------------------------------------------------
# Wider answer window only while the gate is open
# ---------------------------------------------------------------------------


def test_gate_reads_get_the_wider_answer_window() -> None:
    from rigplane.runtime.radio import IcomRadio
    from rigplane.web.radio_poller import CommandQueue

    radio = IcomRadio("192.168.1.100", model="IC-7300")
    poller = RadioPoller(radio, CommandQueue(), radio_state=radio.radio_state)
    scheduler = AcquisitionScheduler(profile=_critical_profile())
    result = scheduler.ensure_fresh(
        (FREQ,),
        max_age=1.0,
        priority=AcquisitionPriority.BACKGROUND,
        reason="startup-gate",
    )
    assert result.request is not None

    assert poller._answer_window_seconds(result.request) == (
        _ACQUISITION_ANSWER_WINDOW_SECONDS
    )
    poller._startup_gate_open = True
    assert poller._answer_window_seconds(result.request) == (
        _STARTUP_GATE_ANSWER_WINDOW_SECONDS
    )
    assert _STARTUP_GATE_ANSWER_WINDOW_SECONDS > _ACQUISITION_ANSWER_WINDOW_SECONDS
    # The expiry path uses that wider window while the gate is open: past
    # the normal window but inside the gate window it has not expired.
    assert (
        poller._acquisition_request_expired(  # noqa: SLF001
            result.request,
            sent_at=100.0,
            now=100.0 + _ACQUISITION_ANSWER_WINDOW_SECONDS + 0.1,
        )
        is False
    )
    # IC-7300 LIVE class (cadence 1.5 s / TTL 3.0 s): the un-gated grace
    # is (3.0 - 1.5) / 2 = 0.75 s, but the healthy-link grace floor
    # follows the answer window, so an open gate lifts it to the 2.0 s
    # gate window. Reverting the floor to the normal window keeps the
    # 0.75 s value in both states.
    live_request = AcquisitionRequest(
        id="live",
        paths=(FREQ,),
        priority=AcquisitionPriority.BACKGROUND,
        reason="startup-gate",
        reasons=("startup-gate",),
        requested_at_monotonic=0.0,
        deadline_monotonic=3.0,
        max_age=3.0,
        timeout=None,
        provider="icom_civ",
        acquisition_method="poll",
        policy=AcquisitionPolicy(cadence_seconds=1.5, freshness_ttl_seconds=3.0),
        capability_ids=(str(FREQ),),
    )
    assert poller._healthy_grace_seconds_for(live_request) == 2.0  # noqa: SLF001
    poller._startup_gate_open = False
    assert poller._healthy_grace_seconds_for(live_request) == 0.75  # noqa: SLF001


# ---------------------------------------------------------------------------
# _startup_gate_open: True during the wait, False on every exit (real poller)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gate_flag_open_during_wait_and_closed_after_normal_close() -> None:
    server, _scheduler = _gate_server("IC-7300", fetched=False)
    poller = _real_poller(server)
    seen: list[bool] = []

    def _tick(now: float) -> None:
        seen.append(poller._startup_gate_open)
        server.command_state_store.apply(_observation(FREQ, 14_074_000, at=now))

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = _tick
    with _fake_gate_clock(clock):
        await _await_initial_state_acquisition(server, sweep=True)

    assert seen and all(seen)
    assert poller._startup_gate_open is False


@pytest.mark.asyncio
async def test_gate_flag_closed_after_silent_release() -> None:
    server, scheduler = _gate_server("IC-7300", fetched=False)
    poller = _real_poller(server)
    radio = server._radio
    seen: list[bool] = []

    def _tick(now: float) -> None:
        seen.append(poller._startup_gate_open)
        # The watchdog declares the link down during the wait; the
        # silent release itself waits for the budget (3 real timeouts,
        # no fetch on this link) at the abort point, as on main.
        radio.conn_state = "reconnecting"  # type: ignore[attr-defined]
        _record_timeout(scheduler, now)

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = _tick
    with _fake_gate_clock(clock):
        await _await_initial_state_acquisition(server, sweep=True)

    assert seen and all(seen)
    assert server._served_with_silent_link is True
    assert poller._startup_gate_open is False


@pytest.mark.asyncio
async def test_gate_flag_closed_after_abort() -> None:
    server, scheduler = _gate_server("IC-7300", fetched=True)
    poller = _real_poller(server)
    seen: list[bool] = []

    def _tick(now: float) -> None:
        seen.append(poller._startup_gate_open)
        _record_timeout(scheduler, now)

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = _tick
    with _fake_gate_clock(clock), pytest.raises(RuntimeError):
        await _await_initial_state_acquisition(server, sweep=True)

    assert seen and all(seen)
    assert poller._startup_gate_open is False


@pytest.mark.asyncio
async def test_gate_flag_closed_after_cancellation() -> None:
    server, _scheduler = _gate_server("IC-7300", fetched=False)
    poller = _real_poller(server)
    seen: list[bool] = []

    def _tick(_now: float) -> None:
        seen.append(poller._startup_gate_open)
        raise asyncio.CancelledError

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = _tick
    with _fake_gate_clock(clock), pytest.raises(asyncio.CancelledError):
        await _await_initial_state_acquisition(server, sweep=True)

    assert seen and all(seen)
    assert poller._startup_gate_open is False


# ---------------------------------------------------------------------------
# No silent release before the budget is spent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_silent_release_before_budget_spent_recovered_link_down() -> None:
    """Historical link-down + recovered link + zero failed reads: no release.

    As on main, the MOR-2841 decision exists only at budget exhaustion;
    with zero failed reads the budget is never spent, so the gate must
    keep waiting (here: run out the fake clock) instead of serving a
    silent link on the durable record alone.
    """

    server, scheduler = _gate_server("IC-7300", fetched=True, freq_read_sent=False)
    radio = server._radio
    radio._civ_link_down_ever_declared = True  # type: ignore[attr-defined]
    radio.conn_state = "connected"  # type: ignore[attr-defined]  # recovered

    clock = _GateClock(stop_at=5.0)
    with _fake_gate_clock(clock), pytest.raises(_GateWindowClosed):
        await _await_initial_state_acquisition(server, sweep=True)

    assert scheduler.consecutive_request_timeouts(FREQ) == 0
    assert scheduler.consecutive_refusals(FREQ) == 0
    assert server._served_with_silent_link is False
    assert scheduler.startup_defect is None

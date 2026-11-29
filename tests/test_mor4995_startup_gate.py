"""MOR-4995: the start-up gate counts real reads and falls back 25 00 -> 03.

Cases, all on the repo's fake gate clock (no real sleeps):

* USB without an initial fetch gets the full budget of real sends;
* silent ``25 00`` with ``03`` answering starts, and the answering
  command is recorded;
* refused (NG) ``25 00`` with ``03`` answering starts;
* both silent still aborts with the existing reason;
* LAN with the initial fetch keeps the ``+1``.

Profiles are the real shipped ones (IC-705, IC-9700, IC-7300, plus the
non-Icom FTX-1); a profile without ``get_freq`` is the real IC-705
profile with that one entry removed from its real ``CommandMap``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from rigplane.commands.command_map import CommandMap
from rigplane.core.acquisition_scheduler import (
    AcquisitionPriority,
    AcquisitionScheduler,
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
from rigplane.profiles import get_radio_profile, resolve_radio_profile
from rigplane.radio_state import RadioState
from rigplane.runtime._state_queries import (
    acquisition_query_from_wire_tuple,
    acquisition_query_resolver_for_profile,
    startup_fallback_query_for_profile,
)
from rigplane.web import web_startup
from rigplane.web.radio_poller import (
    _ACQUISITION_ANSWER_WINDOW_SECONDS,
    _STARTUP_GATE_ANSWER_WINDOW_SECONDS,
    RadioPoller,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import _await_initial_state_acquisition

FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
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


def _profile_without_get_freq(model: str) -> Any:
    profile = get_radio_profile(model)
    assert profile.command_map is not None
    return replace(
        profile,
        command_map=CommandMap(
            {
                name: profile.command_map.get(name)
                for name in profile.command_map
                if name != "get_freq"
            }
        ),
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
        self, scheduler: AcquisitionScheduler, profile: Any, *, fetched: bool
    ) -> None:
        self.radio_state = RadioState()
        self._acquisition_scheduler = scheduler
        self._profile = profile
        self._initial_state_fetched = fetched
        self._INITIAL_STATE_GAP_SERIAL = 0.125
        self._INITIAL_STATE_GAP_LAN = 0.125

    def supports_command(self, _command: str) -> bool:
        return False


def _gate_server(
    model: str, *, fetched: bool, profile: Any = None
) -> tuple[WebServer, AcquisitionScheduler]:
    scheduler = AcquisitionScheduler(profile=_critical_profile())
    radio_profile = profile if profile is not None else get_radio_profile(model)
    radio = _GateRadio(scheduler, radio_profile, fetched=fetched)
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


def _answer_via_fallback(server: WebServer, scheduler: AcquisitionScheduler) -> None:
    server.command_state_store.apply(_observation(FREQ, 14_074_000, at=1.0))
    scheduler.record_answering_command(FREQ, "get_freq (03)")
    scheduler.end_refusals((FREQ,))


# ---------------------------------------------------------------------------
# Resolver: the fallback itself, per real profile
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["IC-705", "IC-9700", "IC-7300"])
def test_fallback_query_is_the_declared_get_freq(model: str) -> None:
    profile = get_radio_profile(model)
    assert profile.command_map is not None
    # Expected shapes come from the profile's own declared wire tuples
    # through the same decoder the resolver uses: ``25 00`` decodes to
    # command 0x25 with data b"\x00" and sub None, not sub=0.
    expected_fallback = acquisition_query_from_wire_tuple(
        profile.command_map.get("get_freq")
    )
    expected_primary = acquisition_query_from_wire_tuple(
        profile.command_map.get("get_selected_freq")
    )
    assert expected_fallback != expected_primary

    assert startup_fallback_query_for_profile(profile, FREQ) == expected_fallback
    resolve = acquisition_query_resolver_for_profile(
        profile, startup_fallback_active=lambda path: path == FREQ
    )
    assert resolve(FREQ) == expected_fallback
    primary = acquisition_query_resolver_for_profile(profile)
    assert primary(FREQ) == expected_primary


def test_profile_without_get_freq_has_no_fallback() -> None:
    profile = _profile_without_get_freq("IC-705")
    assert profile.command_map is not None
    expected_primary = acquisition_query_from_wire_tuple(
        profile.command_map.get("get_selected_freq")
    )

    assert startup_fallback_query_for_profile(profile, FREQ) is None
    resolve = acquisition_query_resolver_for_profile(
        profile, startup_fallback_active=lambda _path: True
    )
    assert resolve(FREQ) == expected_primary


def test_non_icom_profile_has_no_civ_fallback() -> None:
    profile = resolve_radio_profile(model="FTX-1")

    assert startup_fallback_query_for_profile(profile, FREQ) is None


# ---------------------------------------------------------------------------
# Gate attempts: only real sends count unless the fetch ran
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_usb_without_initial_fetch_gets_the_full_real_budget() -> None:
    """Two timed-out real sends must not abort when no fetch ran."""

    server, scheduler = _gate_server(
        "IC-705", fetched=False, profile=_profile_without_get_freq("IC-705")
    )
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
async def test_lan_with_initial_fetch_keeps_the_plus_one() -> None:
    """With the fetch counted, the second real timeout reaches the budget."""

    server, scheduler = _gate_server(
        "IC-7300", fetched=True, profile=_profile_without_get_freq("IC-7300")
    )
    clock = _GateClock(stop_at=30.0)
    clock.on_tick = lambda now: _record_timeout(scheduler, now)

    with _fake_gate_clock(clock), pytest.raises(RuntimeError) as caught:
        await _await_initial_state_acquisition(server, sweep=True)

    assert scheduler.consecutive_request_timeouts(FREQ) == 2
    assert "still unanswered after 3 failed reads" in str(caught.value)
    assert "[reason=critical_path_unanswered]" in str(caught.value)


# ---------------------------------------------------------------------------
# Start-up fallback: 25 00 silent or refused, 03 answers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["IC-705", "IC-9700", "IC-7300"])
@pytest.mark.asyncio
async def test_silent_selected_freq_falls_back_to_get_freq(model: str) -> None:
    server, scheduler = _gate_server(model, fetched=False)

    def _tick(now: float) -> None:
        if scheduler.startup_fallback_active(FREQ):
            _answer_via_fallback(server, scheduler)
        else:
            _record_timeout(scheduler, now)

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = _tick
    with _fake_gate_clock(clock):
        await _await_initial_state_acquisition(server, sweep=True)

    assert scheduler.startup_defect is None
    assert scheduler.answering_command(FREQ) == "get_freq (03)"
    assert scheduler.diagnostics()["answeringCommandByPath"] == {
        str(FREQ): "get_freq (03)"
    }
    # Start-up only: the fallback mark is gone once the gate closes.
    assert scheduler.startup_fallback_active(FREQ) is False


@pytest.mark.parametrize("model", ["IC-705", "IC-9700", "IC-7300"])
@pytest.mark.asyncio
async def test_refused_selected_freq_falls_back_to_get_freq(model: str) -> None:
    server, scheduler = _gate_server(model, fetched=False)

    def _tick(now: float) -> None:
        if scheduler.startup_fallback_active(FREQ):
            _answer_via_fallback(server, scheduler)
        else:
            scheduler.record_read_refusal((FREQ,), now=now)

    clock = _GateClock(stop_at=30.0)
    clock.on_tick = _tick
    with _fake_gate_clock(clock):
        await _await_initial_state_acquisition(server, sweep=True)

    assert scheduler.startup_defect is None
    assert scheduler.answering_command(FREQ) == "get_freq (03)"


@pytest.mark.asyncio
async def test_both_silent_still_aborts_with_the_existing_reason() -> None:
    server, scheduler = _gate_server("IC-9700", fetched=False)
    clock = _GateClock(stop_at=30.0)
    clock.on_tick = lambda now: _record_timeout(scheduler, now)

    with _fake_gate_clock(clock), pytest.raises(RuntimeError) as caught:
        await _await_initial_state_acquisition(server, sweep=True)

    message = str(caught.value)
    assert "receiver.main.active.freq_mode.freq_hz" in message
    assert "still unanswered after 3 failed reads of its request group" in message
    assert "[reason=critical_path_unanswered]" in message
    assert scheduler.consecutive_request_timeouts(FREQ) == 3
    assert scheduler.startup_defect is not None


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
    poller._startup_gate_open = False

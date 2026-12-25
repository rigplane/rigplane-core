"""Minimal acquisition scheduler behavior for MOR-339."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from rigplane.core.acquisition_scheduler import (
    AcquisitionPriority,
    AcquisitionQuery,
    AcquisitionRequest,
    AcquisitionScheduler,
    adaptive_cadence_limit,
    AcquisitionStatus,
    DeclaredCommandDefect,
    MeterObservationCoalescer,
    RadioStateModelService,
    StateFreshnessService,
    derive_tx_active,
    resolve_available_when,
    tx_active,
)
from rigplane.core.observation_adapter import ProviderObservationAdapter
from rigplane.core.state_acquisition_policy import (
    AcquisitionPolicy,
    AdaptiveDecayPolicy,
    AvailabilityClause,
    ExternalCatPauseBehavior,
    FieldAvailability,
    FieldCapability,
    MeterCoalescingPolicy,
    RadioAcquisitionProfile,
    ReconciliationPriority,
    UnavailableReason,
    acquisition_policy_for_class,
)
from rigplane.core.state_pipeline_contracts import (
    ChangeSet,
    FieldChange,
    FieldPath,
    Observation,
    SourceMetadata,
    acquisition_class_for_path,
)
from rigplane.core.state_store import (
    FreshnessClock,
    FreshnessState,
    SnapshotDelta,
    StateSnapshot,
    StateStore,
)
from rigplane.commands.command_map import CommandMap
from rigplane.profiles import get_radio_profile
from rigplane.runtime import _civ_rx
from rigplane.runtime._state_queries import acquisition_query_from_wire_tuple
from rigplane.profiles.rig_loader import load_rig
from _acquisition_query_helpers import (
    acquisition_query,
    civ_frame_parts,
    recording_executor,
)


RIGS_DIR = Path(__file__).parents[1] / "rigs"


@pytest.mark.parametrize(
    ("model", "path", "getter"),
    [
        ("IC-9700", FieldPath.global_("tx_state", "dual_watch"), "get_dual_watch"),
        (
            "IC-705",
            FieldPath.global_("operator_controls", "vox_delay"),
            "get_vox_delay",
        ),
        (
            "IC-7610",
            FieldPath.global_("operator_controls", "vox_delay"),
            "get_vox_delay",
        ),
        (
            "IC-9700",
            FieldPath.global_("operator_controls", "vox_delay"),
            "get_vox_delay",
        ),
    ],
)
def test_profile_query_bytes_replace_scheduler_literals(
    model: str,
    path: FieldPath,
    getter: str,
) -> None:
    profile = get_radio_profile(model)
    assert profile.command_map is not None
    expected = acquisition_query_from_wire_tuple(profile.command_map.get(getter))
    executor, _sent = recording_executor(profile)

    assert executor.query_for_path(path) == expected


@pytest.mark.parametrize("model", ["IC-7300", "IC-7610", "IC-9700"])
def test_missing_ptt_getter_fails_closed(model: str) -> None:
    profile = get_radio_profile(model)
    assert profile.command_map is not None
    without_getter = replace(
        profile,
        command_map=CommandMap(
            {
                name: profile.command_map.get(name)
                for name in profile.command_map
                if name != "get_transceiver_status"
            }
        ),
    )
    executor, _sent = recording_executor(without_getter)

    assert executor.query_for_path(FieldPath.global_("tx_state", "ptt")) is None


def test_profile_command_map_mutation_changes_resolved_query() -> None:
    profile = get_radio_profile("IC-9700")
    assert profile.command_map is not None
    changed = replace(
        profile,
        command_map=CommandMap(
            {
                **{name: profile.command_map.get(name) for name in profile.command_map},
                "get_dual_watch": (0x16, 0x5A),
            }
        ),
    )
    executor, _sent = recording_executor(changed)
    path = FieldPath.global_("tx_state", "dual_watch")

    assert changed.command_map is not None
    assert executor.query_for_path(path) == acquisition_query_from_wire_tuple(
        changed.command_map.get("get_dual_watch")
    )


def test_profile_resolvers_used_sequentially_do_not_leak_queries() -> None:
    path = FieldPath.global_("operator_controls", "vox_delay")
    ic705 = get_radio_profile("IC-705")
    ic9700 = get_radio_profile("IC-9700")
    first, _sent = recording_executor(ic705)
    second, _sent = recording_executor(ic9700)

    assert first.query_for_path(path) == acquisition_query(
        0x1A, sub=0x05, data=b"\x03\x59"
    )
    assert second.query_for_path(path) == acquisition_query(
        0x1A, sub=0x05, data=b"\x03\x30"
    )
    assert first.query_for_path(path) == acquisition_query(
        0x1A, sub=0x05, data=b"\x03\x59"
    )


def test_ic7300_removed_apf_getters_resolve_none() -> None:
    profile = get_radio_profile("IC-7300")
    executor, _sent = recording_executor(profile)
    audio_peak = FieldPath.receiver("main", "operator_controls", "audio_peak_filter")
    apf_level = FieldPath.receiver("main", "operator_controls", "apf_type_level")

    assert profile.command_map is not None
    assert not profile.command_map.has("get_audio_peak_filter")
    assert not profile.command_map.has("get_apf_type_level")
    assert executor.query_for_path(audio_peak) is None
    assert executor.query_for_path(apf_level) is None
    assert profile.state_acquisition is not None
    assert audio_peak not in profile.state_acquisition.capabilities


def _source() -> SourceMetadata:
    return SourceMetadata(source="poll_response", provider="test", transport="fake")


def _observation(
    path: FieldPath,
    value: Any,
    *,
    at: float,
    max_age: float | None = None,
) -> Observation:
    return Observation(
        path=path,
        value=value,
        source=_source(),
        timestamp_monotonic=at,
        max_age=max_age,
    )


def _changeset(
    *,
    changes: tuple[FieldChange, ...] = (),
    at: float,
) -> ChangeSet:
    return ChangeSet(
        revision=1 if changes else 0,
        freshness_revision=1,
        observation_seq=1,
        changes=changes,
        timestamp_monotonic=at,
        sources=(_source(),),
    )


# MOR-4058: a read the radio refuses (CI-V FA) is a terminal answer.

_TUNER = FieldPath.global_("operator_controls", "tuner_status")
_POWER = FieldPath.global_("operator_controls", "power_level")
_REFUSAL_POLICY = AcquisitionPolicy(
    cadence_seconds=2.0,
    freshness_ttl_seconds=120.0,
    adaptive_decay=AdaptiveDecayPolicy(
        enabled=True, idle_multiplier=2.0, max_cadence_seconds=30.0
    ),
)


def _refusal_scheduler(
    clock: FreshnessClock, *paths: FieldPath
) -> AcquisitionScheduler:
    return AcquisitionScheduler(
        profile=_profile(paths, field_policies=dict.fromkeys(paths, _REFUSAL_POLICY)),
        clock=clock,
    )


def _dispatch(scheduler: AcquisitionScheduler, now: float) -> AcquisitionRequest:
    request = scheduler.due_requests(now=now)[0]
    scheduler.record_dispatch(request.id, paths=request.paths, now=now)
    return request


def test_refusal_completes_the_request_without_a_timeout() -> None:
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER)
    _dispatch(scheduler, clock.now())

    scheduler.record_read_refusal((_TUNER,), now=clock.now() + 0.01)

    diagnostics = scheduler.diagnostics()
    assert scheduler.pending_requests() == ()
    assert diagnostics["failureCountByReason"] == {"acquisition_request_refused": 1}
    assert scheduler.consecutive_request_timeouts(_TUNER) == 0
    assert scheduler.consecutive_refusals(_TUNER) == 1


def test_refusal_before_the_send_does_not_complete_the_request() -> None:
    """A refusal older than the request's own send answers an earlier read."""
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER)
    request = scheduler.due_requests(now=clock.now())[0]

    scheduler.record_read_refusal((_TUNER,), now=clock.now())

    assert scheduler.pending_requests()[0].id == request.id
    assert scheduler.consecutive_refusals(_TUNER) == 1


def test_a_mixed_queued_request_is_dispatched_without_its_refused_path() -> None:
    """MOR-4063: a refusal arriving while a mixed automatic request sits
    queued (never sent) withholds the refused path from the dispatch view;
    the eligible sibling still goes out. The queued request itself keeps
    every path, so the refused path rejoins once its retry delay expires."""
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER, _POWER)
    request = scheduler.due_requests(now=clock.now())[0]
    assert set(request.paths) == {_TUNER, _POWER}

    scheduler.record_read_refusal((_TUNER,), now=clock.now())

    surviving = tuple(path for path in request.paths if path != _TUNER)
    assert [view.paths for view in scheduler.dispatchable_requests()] == [surviving]
    queued = scheduler.pending_requests()
    assert len(queued) == 1 and queued[0].id == request.id
    assert set(queued[0].paths) == {_TUNER, _POWER}  # withheld, not deleted


def test_a_narrowed_dispatch_view_claims_the_queued_request() -> None:
    """MOR-4063: ``try_claim`` must find the queued entry by id -- the
    dispatch view's first path need not be the path the entry is stored
    under once a refused path is withheld from a mixed request."""
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER, _POWER)
    request = scheduler.due_requests(now=clock.now())[0]

    scheduler.record_read_refusal((request.paths[0],), now=clock.now())
    (view,) = scheduler.dispatchable_requests()
    assert len(view.paths) == 1 and view.id == request.id

    seat = object()
    assert scheduler.try_claim(view, claimant=seat, provider_generation=0)
    assert scheduler.claim_is_current(view, claimant=seat, provider_generation=0)


@pytest.mark.parametrize("name", ["freq_hz", "mode"])
def test_only_the_active_freq_mode_pair_is_startup_critical(name: str) -> None:
    """MOR-5291: A/B slot leaves and unselected readings are optional.

    The live tuning pair is the ACTIVE (or slotless) frequency and mode; a
    refused or unanswered slot or unselected read must not abort web startup.
    """
    from rigplane.core.state_pipeline_contracts import startup_critical_path

    assert startup_critical_path(FieldPath.active("0", "freq_mode", name))
    assert startup_critical_path(FieldPath.receiver("0", "freq_mode", name))
    assert not startup_critical_path(FieldPath.unselected("0", "freq_mode", name))
    for slot in ("A", "B"):
        assert not startup_critical_path(
            FieldPath.vfo_slot("0", slot, "freq_mode", name)
        )


def test_refused_path_leaves_the_startup_set_unless_safety_critical() -> None:
    """MOR-4456: only a refused freq/mode read still blocks the startup set.

    PTT and split left the startup-critical set, so a refused read of
    either leaves the unobserved startup set at once — like any other
    non-critical refusal — while a refused freq read (the live tuning
    pair) still blocks it.
    """
    from rigplane.core.state_pipeline_contracts import startup_critical_path

    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    ptt = FieldPath.global_("tx_state", "ptt")
    split = FieldPath.global_("tx_state", "split")
    assert startup_critical_path(freq)
    assert not startup_critical_path(ptt)
    assert not startup_critical_path(split)
    scheduler = _refusal_scheduler(FreshnessClock(start=0.0), _TUNER, freq, ptt, split)
    assert set(scheduler.unobserved_startup_paths(())) == {_TUNER, freq, ptt, split}

    scheduler.record_read_refusal((_TUNER, freq, ptt, split), now=1.0)

    assert scheduler.unobserved_startup_paths(()) == (freq,)


def test_refused_lone_group_is_asked_again_at_its_idle_ceiling() -> None:
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER)
    _dispatch(scheduler, clock.now())

    scheduler.record_read_refusal((_TUNER,), now=clock.now())

    clock.advance(29.9)
    assert scheduler.due_requests(now=clock.now()) == ()
    clock.advance(0.1)
    assert scheduler.due_requests(now=clock.now())[0].paths == (_TUNER,)


def test_refused_path_is_not_asked_on_every_cadence_of_its_siblings() -> None:
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER, _POWER)
    request = _dispatch(scheduler, clock.now())
    assert set(request.paths) == {_TUNER, _POWER}

    scheduler.record_acquisition_result(
        replace(request, paths=(_POWER,)), _changeset(at=clock.now())
    )
    scheduler.record_read_refusal((_TUNER,), now=clock.now())

    for level in range(14):  # the siblings' 2 s cadence, up to the 30 s retry
        clock.advance(2.0)
        sibling = _dispatch(scheduler, clock.now())
        assert sibling.paths == (_POWER,)
        moved = FieldChange(path=_POWER, previous=level, current=level + 1)
        scheduler.record_acquisition_result(
            sibling, _changeset(changes=(moved,), at=clock.now())
        )
    clock.advance(2.0)
    assert set(scheduler.due_requests(now=clock.now())[0].paths) == {_TUNER, _POWER}


def test_an_answer_ends_the_refusal(caplog: pytest.LogCaptureFixture) -> None:
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER)
    _dispatch(scheduler, clock.now())
    with caplog.at_level(logging.INFO, logger="rigplane.core.acquisition_scheduler"):
        scheduler.record_read_refusal((_TUNER,), now=clock.now())
        scheduler.record_read_refusal((_TUNER,), now=clock.now())
        clock.advance(30.0)
        retry = _dispatch(scheduler, clock.now())
        scheduler.end_refusals((_TUNER,))
        scheduler.record_acquisition_result(
            retry,
            _changeset(
                changes=(FieldChange(path=_TUNER, previous=None, current=1),),
                at=clock.now(),
            ),
        )

    assert scheduler.consecutive_refusals(_TUNER) == 0
    assert scheduler.unobserved_startup_paths(()) == (_TUNER,)
    clock.advance(2.0)
    assert scheduler.due_requests(now=clock.now())[0].paths == (_TUNER,)
    messages = [r.getMessage() for r in caplog.records]
    refused = [m for m in messages if "refused the read of" in m]
    assert refused == [
        "acquisition: the radio refused the read of "
        "global.operator_controls.tuner_status; treating it as answered "
        "(unavailable) until it answers"
    ]
    assert any("answered again after a refusal" in m for m in messages)


_VOX = FieldPath.global_("tx_state", "vox_on")
_VOX_POLICY = AcquisitionPolicy(cadence_seconds=None, freshness_ttl_seconds=25.0)


def _non_polling_scheduler(clock: FreshnessClock) -> AcquisitionScheduler:
    """IC-705's ``vox_on`` shape: a primed, non-polling menu read."""
    return AcquisitionScheduler(
        profile=RadioAcquisitionProfile(
            provider="test_provider",
            capabilities=(
                FieldCapability(path=_VOX, command_response_observable=True),
            ),
            field_policies={_VOX: _VOX_POLICY},
        ),
        clock=clock,
    )


def test_refused_non_polling_field_is_not_primed_again_before_its_retry() -> None:
    """Pre-review finding 2: priming honours the refusal's retry delay."""
    clock = FreshnessClock(start=100.0)
    scheduler = _non_polling_scheduler(clock)
    primed = scheduler.prime_unobserved(observed_paths=())[0]
    scheduler.record_dispatch(primed.id, paths=primed.paths, now=clock.now())
    scheduler.record_read_refusal((_VOX,), now=clock.now())
    retry = adaptive_cadence_limit(_VOX_POLICY)
    assert retry is not None and retry > 5.0

    clock.advance(5.0)  # the freshness service's adaptive re-prime interval
    assert scheduler.prime_unobserved(observed_paths=()) == ()
    assert scheduler.pending_requests() == ()

    clock.advance(retry - 5.0)
    assert scheduler.prime_unobserved(observed_paths=())[0].paths == (_VOX,)


def test_automatic_refresh_of_a_refused_path_waits_for_its_retry() -> None:
    clock = FreshnessClock(start=100.0)
    scheduler = _non_polling_scheduler(clock)
    scheduler.record_read_refusal((_VOX,), now=clock.now())

    background = scheduler.ensure_fresh(
        _VOX, max_age=1.0, priority=AcquisitionPriority.RECONCILIATION, reason="stale"
    )
    assert background.request is None
    assert scheduler.pending_requests() == ()

    asked = scheduler.ensure_fresh(
        _VOX, max_age=1.0, priority=AcquisitionPriority.USER, reason="rigctld-get"
    )
    assert asked.request is not None, "a read asked for by name still goes out"


def test_queued_unsent_automatic_request_is_withheld_after_a_refusal() -> None:
    """A request queued before the refusal arrived stays pending but unsent
    until the retry."""
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER)
    queued = scheduler.due_requests(now=clock.now())[0]
    sent_earlier = replace(queued, paths=(_TUNER,))
    scheduler.record_read_refusal(sent_earlier.paths, now=clock.now() - 1.0)
    assert scheduler.pending_requests()[0].id == queued.id

    assert scheduler.dispatchable_requests() == ()

    clock.advance(adaptive_cadence_limit(_REFUSAL_POLICY) or 0.0)
    assert scheduler.dispatchable_requests()[0].id == queued.id


# MOR-3856: an optional read that gets no answer within its declared
# window is unavailable, like a refused read (MOR-4058).


def test_unanswered_optional_read_leaves_the_startup_set() -> None:
    """Only a freq/mode read still blocks after its window lapses.

    A read that got no answer within its declared window marks its
    non-critical paths unavailable: they leave the unobserved startup set
    exactly like a refused read (MOR-4058), while a critical one (the
    live tuning pair) keeps blocking — the gate counts its failed
    attempts separately.
    """
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    ptt = FieldPath.global_("tx_state", "ptt")
    scheduler = _refusal_scheduler(FreshnessClock(start=0.0), _TUNER, freq, ptt)
    assert set(scheduler.unobserved_startup_paths(())) == {_TUNER, freq, ptt}

    scheduler.record_read_timeout((_TUNER, freq, ptt), now=1.0)

    assert scheduler.unobserved_startup_paths(()) == (freq,)
    assert scheduler.unanswered_paths() == frozenset({_TUNER, freq, ptt})


def test_terminal_timeout_on_a_drain_seat_keeps_the_gate_deadline() -> None:
    """A drain seat's terminal timeout is NOT the MOR-3856 window.

    The web gate's MOR-2749/MOR-4456 non-critical deadline owns that
    case for CI-V seats: the path stays in the startup set and is served
    unknown after the gate's own deadline, so the terminal failure
    records no unanswered mark. Only a backend that owns its read window
    (the Yaesu CAT adapter) records one.
    """
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER)
    request = _dispatch(scheduler, clock.now())

    scheduler.record_acquisition_failure(
        request,
        reason="acquisition_request_timeout",
        now=clock.now() + 0.5,
        link_healthy=False,
    )

    assert scheduler.unanswered_paths() == frozenset()
    assert scheduler.unobserved_startup_paths(()) == (_TUNER,)


def test_unanswered_read_is_marked_on_the_scheduler_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER)
    with caplog.at_level(logging.INFO, logger="rigplane.core.acquisition_scheduler"):
        scheduler.record_read_timeout((_TUNER,), now=clock.now())
        scheduler.record_read_timeout((_TUNER,), now=clock.now())

    messages = [r.getMessage() for r in caplog.records]
    unanswered = [m for m in messages if "did not answer the read of" in m]
    assert unanswered == [
        "acquisition: the radio did not answer the read of "
        "global.operator_controls.tuner_status within its window; "
        "treating it as unavailable until it answers"
    ]


def test_an_answer_ends_the_unanswered_marking() -> None:
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER)
    scheduler.record_read_timeout((_TUNER,), now=clock.now())
    assert scheduler.unanswered_paths() == frozenset({_TUNER})

    scheduler.end_refusals((_TUNER,))

    assert scheduler.unanswered_paths() == frozenset()
    assert scheduler.unobserved_startup_paths(()) == (_TUNER,)


def test_unanswered_marking_does_not_count_as_a_refusal() -> None:
    """The two ledgers stay separate: a timeout is not a NAK (MOR-4058)."""
    clock = FreshnessClock(start=100.0)
    scheduler = _refusal_scheduler(clock, _TUNER)
    scheduler.record_read_timeout((_TUNER,), now=clock.now())

    assert scheduler.consecutive_refusals(_TUNER) == 0
    assert scheduler.refused_paths() == frozenset()


def test_unanswered_prime_is_not_requeued_before_its_retry() -> None:
    """The gate sweep stops re-priming a never-answering optional read.

    Mirrors the refusal behaviour: an automatic (BACKGROUND) ask of a
    marked path waits out the retry delay; a read asked for by name
    still goes out.
    """
    clock = FreshnessClock(start=100.0)
    scheduler = _non_polling_scheduler(clock)
    primed = scheduler.prime_unobserved(observed_paths=())[0]
    scheduler.record_dispatch(primed.id, paths=primed.paths, now=clock.now())
    scheduler.record_read_timeout((_VOX,), now=clock.now())
    retry = adaptive_cadence_limit(_VOX_POLICY)
    assert retry is not None and retry > 5.0

    clock.advance(5.0)  # the freshness service's adaptive re-prime interval
    assert scheduler.prime_unobserved(observed_paths=()) == ()
    assert scheduler.pending_requests() == ()

    clock.advance(retry - 5.0)
    assert scheduler.prime_unobserved(observed_paths=())[0].paths == (_VOX,)


def _profile(
    paths: Iterable[FieldPath],
    *,
    default_policy: AcquisitionPolicy | None = None,
    field_policies: dict[FieldPath, AcquisitionPolicy] | None = None,
) -> RadioAcquisitionProfile:
    return RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=tuple(
            FieldCapability(
                path=path,
                polling=True,
                stream_like=path.family.value == "meters",
                command_response_observable=path.family.value == "operator_controls",
                supported_controls=(
                    ("set_level",) if path.family.value == "operator_controls" else ()
                ),
            )
            for path in paths
        ),
        default_policy=default_policy or AcquisitionPolicy(),
        field_policies=field_policies or {},
    )


def test_model_service_returns_fresh_snapshot_without_queueing_acquisition() -> None:
    clock = FreshnessClock(start=10.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    store = StateStore(freshness_clock=clock)
    store.apply(_observation(freq, 14_074_000, at=clock.now(), max_age=5.0))
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)
    service = RadioStateModelService(store=store, scheduler=scheduler, clock=clock)

    result = service.ensure_fresh(
        freq,
        max_age=2.0,
        priority=AcquisitionPriority.USER,
        reason="rigctld-get",
    )

    assert result.status is AcquisitionStatus.FRESH
    assert result.fields[0].path == freq
    assert result.fields[0].value == 14_074_000
    assert result.request is None
    assert scheduler.pending_requests() == ()


def test_model_service_queues_backend_neutral_request_for_stale_field() -> None:
    clock = FreshnessClock(start=20.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    store = StateStore(freshness_clock=clock)
    store.apply(_observation(freq, 7_074_000, at=clock.now(), max_age=0.5))
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)
    service = RadioStateModelService(store=store, scheduler=scheduler, clock=clock)
    clock.advance(0.6)
    store.mark_stale_due()

    result = service.ensure_fresh(
        freq,
        max_age=0.25,
        priority="user",
        reason="web-snapshot",
        timeout=1.5,
    )

    assert result.status is AcquisitionStatus.QUEUED
    assert result.request is not None
    assert result.request.paths == (freq,)
    assert result.request.provider == "test_provider"
    assert result.request.priority is AcquisitionPriority.USER
    assert result.request.reason == "web-snapshot"
    assert result.request.max_age == 0.25
    assert result.request.timeout == 1.5
    assert result.request.deadline_monotonic == 20.85
    assert result.request.acquisition_method == "poll"
    # freq_hz is pollable with no own entry, so it resolves to its live
    # class policy (MOR-2574 step 2): TTL 2.0 s, not the 15.0 s default.
    assert result.request.policy.freshness_ttl_seconds == 2.0
    assert scheduler.pending_requests() == (result.request,)


def test_ensure_fresh_is_synchronous_fire_and_queue_contract() -> None:
    """MOR-431: ensure_fresh is a plain method (not a coroutine), returns a
    concrete result synchronously, and only *enqueues* the backend request.

    Asserts the documented contract: callers must NOT await it, the request is
    queued (not yet executed), and ``timeout`` lands on the AcquisitionRequest
    for the backend executor — there is no caller await for that timeout.
    """

    clock = FreshnessClock(start=70.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)
    service = RadioStateModelService(store=store, scheduler=scheduler, clock=clock)

    # Not a coroutine function: a caller that ``await``-ed it would crash.
    assert not asyncio.iscoroutinefunction(service.ensure_fresh)

    result = service.ensure_fresh(
        freq,
        max_age=0.25,
        priority=AcquisitionPriority.USER,
        reason="contract-check",
        timeout=2.0,
    )

    # Returns a concrete (non-awaitable) result synchronously.
    assert not asyncio.iscoroutine(result)
    # The field was missing, so acquisition is only queued — never executed
    # inline. No backend read has happened on return.
    assert result.status is AcquisitionStatus.QUEUED
    assert result.fields == ()
    assert result.request is not None
    # timeout is carried for the backend executor, not consumed as a caller
    # await budget.
    assert result.request.timeout == 2.0
    assert scheduler.pending_requests() == (result.request,)


def test_duplicate_requests_coalesce_with_highest_priority_and_urgent_deadline() -> (
    None
):
    clock = FreshnessClock(start=30.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)

    low = scheduler.ensure_fresh(
        freq,
        max_age=5.0,
        priority=AcquisitionPriority.BACKGROUND,
        reason="telemetry",
        timeout=10.0,
    )
    clock.advance(1.0)
    high = scheduler.ensure_fresh(
        freq,
        max_age=0.5,
        priority=AcquisitionPriority.USER,
        reason="user-read",
        timeout=2.0,
    )

    assert low.status is AcquisitionStatus.QUEUED
    assert high.status is AcquisitionStatus.QUEUED
    assert high.request is not None
    assert low.request is not None
    assert high.request.id == low.request.id
    assert high.request.priority is AcquisitionPriority.USER
    assert high.request.max_age == 0.5
    assert high.request.deadline_monotonic == 31.5
    assert high.request.reasons == ("telemetry", "user-read")
    assert scheduler.pending_requests() == (high.request,)


def test_same_family_requests_share_one_acquisition_request() -> None:
    clock = FreshnessClock(start=35.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    scheduler = AcquisitionScheduler(profile=_profile([freq, mode]), clock=clock)

    freq_result = scheduler.ensure_fresh(
        freq,
        max_age=5.0,
        priority="background",
        reason="background-freq",
        timeout=10.0,
    )
    clock.advance(1.0)
    mode_result = scheduler.ensure_fresh(
        mode,
        max_age=0.5,
        priority="user",
        reason="visible-mode",
        timeout=2.0,
    )

    assert freq_result.request is not None
    assert mode_result.request is not None
    assert mode_result.request.id == freq_result.request.id
    assert mode_result.request.paths == (freq, mode)
    assert mode_result.request.priority is AcquisitionPriority.USER
    assert mode_result.request.deadline_monotonic == 36.5
    assert mode_result.request.max_age == 0.5
    assert mode_result.request.timeout == 2.0
    assert mode_result.request.reasons == ("background-freq", "visible-mode")
    assert scheduler.pending_requests() == (mode_result.request,)


def test_recording_older_coalesced_request_preserves_newer_pending_paths() -> None:
    clock = FreshnessClock(start=36.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    scheduler = AcquisitionScheduler(profile=_profile([freq, mode]), clock=clock)

    freq_result = scheduler.ensure_fresh(
        freq,
        max_age=5.0,
        priority="background",
        reason="background-freq",
        timeout=10.0,
    )
    assert freq_result.request is not None
    stale_executor_copy = freq_result.request
    mode_result = scheduler.ensure_fresh(
        mode,
        max_age=0.5,
        priority="user",
        reason="visible-mode",
        timeout=2.0,
    )
    assert mode_result.request is not None
    assert mode_result.request.id == stale_executor_copy.id
    assert mode_result.request.paths == (freq, mode)

    scheduler.record_acquisition_result(
        stale_executor_copy,
        _changeset(
            changes=(FieldChange(path=freq, previous=7_074_000, current=14_074_000),),
            at=clock.now(),
        ),
    )

    pending = scheduler.pending_requests()
    assert len(pending) == 1
    assert pending[0].id == stale_executor_copy.id
    assert pending[0].paths == (mode,)


def test_user_facing_requests_preempt_background_telemetry() -> None:
    clock = FreshnessClock(start=40.0)
    meter = FieldPath.receiver("main", "meters", "s_meter")
    mode = FieldPath.active("main", "freq_mode", "mode")
    scheduler = AcquisitionScheduler(profile=_profile([meter, mode]), clock=clock)

    background = scheduler.ensure_fresh(
        meter,
        max_age=1.0,
        priority="background",
        reason="meter-tick",
    )
    user = scheduler.ensure_fresh(
        mode,
        max_age=1.0,
        priority="user",
        reason="visible-mode",
    )

    assert background.request is not None
    assert user.request is not None
    assert scheduler.pending_requests() == (user.request, background.request)


def test_external_cat_pause_defers_conflicting_polling_and_resume_queues_it() -> None:
    clock = FreshnessClock(start=50.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)

    scheduler.pause_external_cat(owner="hamlib-client", reason="raw-cat-session")
    paused = scheduler.ensure_fresh(
        freq,
        max_age=0.5,
        priority="user",
        reason="rigctld-get",
    )

    assert paused.status is AcquisitionStatus.DEFERRED
    assert paused.request is None
    assert scheduler.pending_requests() == ()
    resumed = scheduler.resume_external_cat()
    assert len(resumed) == 1
    assert resumed[0].paths == (freq,)
    assert resumed[0].external_cat_owner == "hamlib-client"
    assert scheduler.pending_requests() == resumed


def test_external_cat_pause_hides_existing_conflicting_poll_request() -> None:
    clock = FreshnessClock(start=51.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)

    result = scheduler.ensure_fresh(
        freq,
        max_age=0.5,
        priority="background",
        reason="background-poll",
    )
    assert result.request is not None
    assert scheduler.pending_requests() == (result.request,)

    scheduler.pause_external_cat(owner="hamlib-client", reason="raw-cat-session")

    assert scheduler.pending_requests() == ()


def test_external_cat_continue_policy_allows_non_conflicting_request() -> None:
    clock = FreshnessClock(start=60.0)
    ptt = FieldPath.global_("tx_state", "ptt")
    profile = _profile(
        [ptt],
        field_policies={
            # Declared per path: ptt is pollable, so without an entry it
            # would resolve to its keying class policy (MOR-2574 step 2),
            # which carries the default pause behaviour this test overrides.
            ptt: AcquisitionPolicy(
                external_cat_pause=ExternalCatPauseBehavior.CONTINUE,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    scheduler.pause_external_cat(owner="hamlib-client")
    result = scheduler.ensure_fresh(
        ptt,
        max_age=1.0,
        priority="reconciliation",
        reason="ptt-reconcile",
    )

    assert result.status is AcquisitionStatus.QUEUED
    assert result.request is not None
    assert result.request.external_cat_paused is True


def test_external_cat_pause_preserves_existing_continue_policy_request() -> None:
    clock = FreshnessClock(start=61.0)
    ptt = FieldPath.global_("tx_state", "ptt")
    profile = _profile(
        [ptt],
        field_policies={
            # Declared per path: ptt is pollable, so without an entry it
            # would resolve to its keying class policy (MOR-2574 step 2),
            # which carries the default pause behaviour this test overrides.
            ptt: AcquisitionPolicy(
                external_cat_pause=ExternalCatPauseBehavior.CONTINUE,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    result = scheduler.ensure_fresh(
        ptt,
        max_age=1.0,
        priority="reconciliation",
        reason="ptt-reconcile",
    )
    assert result.request is not None

    scheduler.pause_external_cat(owner="hamlib-client", reason="raw-cat-session")

    assert scheduler.pending_requests() == (result.request,)


def test_external_cat_pause_defers_only_pause_policy_groups() -> None:
    clock = FreshnessClock(start=62.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    ptt = FieldPath.global_("tx_state", "ptt")
    profile = _profile(
        [freq, ptt],
        field_policies={
            freq: AcquisitionPolicy(
                external_cat_pause=ExternalCatPauseBehavior.PAUSE_POLLING,
            ),
            ptt: AcquisitionPolicy(
                external_cat_pause=ExternalCatPauseBehavior.CONTINUE,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    scheduler.pause_external_cat(owner="hamlib-client")
    result = scheduler.ensure_fresh(
        [ptt, freq],
        max_age=1.0,
        priority="user",
        reason="mixed-snapshot",
    )

    assert result.status is AcquisitionStatus.QUEUED
    assert result.request is not None
    assert result.request.paths == (ptt,)
    assert result.request.external_cat_paused is True
    assert scheduler.pending_requests() == (result.request,)

    resumed = scheduler.resume_external_cat()

    assert len(resumed) == 1
    assert resumed[0].paths == (freq,)
    assert scheduler.pending_requests() == (result.request, resumed[0])


def test_external_cat_resume_requeues_existing_deferred_request_once() -> None:
    clock = FreshnessClock(start=62.5)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)

    result = scheduler.ensure_fresh(
        freq,
        max_age=0.5,
        priority="background",
        reason="background-poll",
        timeout=2.0,
    )
    assert result.request is not None

    scheduler.pause_external_cat(owner="hamlib-client", reason="raw-cat-session")
    assert scheduler.pending_requests() == ()

    resumed = scheduler.resume_external_cat()

    assert len(resumed) == 1
    assert resumed[0].paths == (freq,)
    assert resumed[0].priority is AcquisitionPriority.BACKGROUND
    assert resumed[0].reason == "background-poll"
    assert resumed[0].reasons == ("background-poll",)
    assert resumed[0].max_age == 0.5
    assert resumed[0].timeout == 2.0
    assert resumed[0].requested_at_monotonic == 62.5
    assert resumed[0].deadline_monotonic == 63.0
    assert resumed[0].external_cat_owner == "hamlib-client"
    assert scheduler.pending_requests() == resumed
    assert scheduler.resume_external_cat() == ()
    assert scheduler.pending_requests() == resumed


def test_external_cat_resume_dedupes_same_family_deferred_requests() -> None:
    clock = FreshnessClock(start=63.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    scheduler = AcquisitionScheduler(profile=_profile([freq, mode]), clock=clock)

    scheduler.pause_external_cat(owner="hamlib-client")
    freq_result = scheduler.ensure_fresh(
        freq,
        max_age=5.0,
        priority="background",
        reason="background-freq",
    )
    clock.advance(1.0)
    mode_result = scheduler.ensure_fresh(
        mode,
        max_age=0.5,
        priority="user",
        reason="visible-mode",
    )

    assert freq_result.status is AcquisitionStatus.DEFERRED
    assert mode_result.status is AcquisitionStatus.DEFERRED
    assert scheduler.pending_requests() == ()

    resumed = scheduler.resume_external_cat()

    assert len(resumed) == 1
    assert resumed[0].paths == (freq, mode)
    assert resumed[0].priority is AcquisitionPriority.USER
    assert resumed[0].max_age == 0.5
    assert resumed[0].deadline_monotonic == 64.5
    assert resumed[0].reasons == ("background-freq", "visible-mode")
    assert scheduler.pending_requests() == resumed


def test_capability_metadata_reports_unavailable_without_backend_delivery() -> None:
    clock = FreshnessClock(start=70.0)
    power = FieldPath.global_("tx_state", "power_on")
    profile = RadioAcquisitionProfile(
        provider="external_rigctld",
        capabilities=(
            FieldCapability(
                path=power,
                availability=FieldAvailability.UNSUPPORTED,
                diagnostic="Hamlib model does not expose power state",
            ),
        ),
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    result = scheduler.ensure_fresh(
        power,
        max_age=1.0,
        priority="user",
        reason="startup-read",
    )

    assert result.status is AcquisitionStatus.UNAVAILABLE
    assert result.request is None
    assert "does not expose power state" in result.message


def test_policy_inputs_for_meters_and_slow_controls_are_preserved_on_request() -> None:
    clock = FreshnessClock(start=80.0)
    meter = FieldPath.receiver("main", "meters", "s_meter")
    af_level = FieldPath.receiver("main", "operator_controls", "af_level")
    profile = _profile(
        [meter, af_level],
        field_policies={
            meter: AcquisitionPolicy(
                cadence_seconds=0.2,
                freshness_ttl_seconds=0.6,
                meter_coalescing=MeterCoalescingPolicy(window_seconds=0.1),
            ),
            af_level: AcquisitionPolicy(
                cadence_seconds=30.0,
                freshness_ttl_seconds=120.0,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    meter_result = scheduler.ensure_fresh(
        meter,
        max_age=0.3,
        priority="background",
        reason="meter-refresh",
    )
    control_result = scheduler.ensure_fresh(
        af_level,
        max_age=60.0,
        priority="normal",
        reason="settings-panel",
    )

    assert meter_result.request is not None
    assert control_result.request is not None
    assert meter_result.request.policy.meter_coalescing is not None
    assert meter_result.request.policy.meter_coalescing.window_seconds == 0.1
    assert control_result.request.policy.cadence_seconds == 30.0
    assert control_result.request.acquisition_method == "poll"


def test_mixed_pollable_and_unsolicited_paths_are_not_emitted_as_one_poll() -> None:
    clock = FreshnessClock(start=85.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    ptt = FieldPath.global_("tx_state", "ptt")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=freq, polling=True),
            FieldCapability(path=ptt, unsolicited_push=True),
        ),
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    result = scheduler.ensure_fresh(
        [freq, ptt],
        max_age=1.0,
        priority="user",
        reason="snapshot",
    )

    assert result.status is AcquisitionStatus.QUEUED
    requests = scheduler.pending_requests()
    assert len(requests) == 2
    assert not any(
        request.acquisition_method == "poll" and set(request.paths) == {freq, ptt}
        for request in requests
    )
    requests_by_path = {request.paths: request for request in requests}
    assert requests_by_path[(freq,)].acquisition_method == "poll"
    assert requests_by_path[(ptt,)].acquisition_method == "wait_for_unsolicited"


def test_policy_preferred_command_response_beats_polling_capability() -> None:
    clock = FreshnessClock(start=85.5)
    mode = FieldPath.active("main", "freq_mode", "mode")
    profile = RadioAcquisitionProfile(
        provider="x6200_like",
        capabilities=(
            FieldCapability(
                path=mode,
                polling=True,
                command_response_observable=True,
            ),
        ),
        field_policies={
            mode: AcquisitionPolicy(
                reconciliation_priority=ReconciliationPriority.COMMAND_RESPONSE,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    result = scheduler.ensure_fresh(
        mode,
        max_age=1.0,
        priority="reconciliation",
        reason="x6200-mode-reconcile",
    )

    assert result.status is AcquisitionStatus.QUEUED
    assert result.request is not None
    assert result.request.acquisition_method == "command_response"


def test_mixed_meter_and_frequency_request_preserves_meter_coalescing_policy() -> None:
    clock = FreshnessClock(start=86.0)
    meter = FieldPath.receiver("main", "meters", "s_meter")
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    profile = _profile(
        [meter, freq],
        field_policies={
            meter: AcquisitionPolicy(
                cadence_seconds=0.2,
                freshness_ttl_seconds=0.6,
                meter_coalescing=MeterCoalescingPolicy(window_seconds=0.1),
            ),
            freq: AcquisitionPolicy(
                cadence_seconds=5.0,
                freshness_ttl_seconds=15.0,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    result = scheduler.ensure_fresh(
        [meter, freq],
        max_age=1.0,
        priority="normal",
        reason="mixed-panel",
    )

    assert result.status is AcquisitionStatus.QUEUED
    requests = scheduler.pending_requests()
    assert len(requests) == 2
    requests_by_path = {request.paths: request for request in requests}
    meter_request = requests_by_path[(meter,)]
    freq_request = requests_by_path[(freq,)]
    assert meter_request.policy.meter_coalescing is not None
    assert meter_request.policy.meter_coalescing.window_seconds == 0.1
    assert freq_request.policy.meter_coalescing is None


def test_scheduler_output_can_return_observation_applied_through_state_store() -> None:
    clock = FreshnessClock(start=90.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)
    service = RadioStateModelService(store=store, scheduler=scheduler, clock=clock)

    result = service.ensure_fresh(
        freq,
        max_age=1.0,
        priority="user",
        reason="initial-snapshot",
    )
    assert result.request is not None

    change = store.apply(
        Observation(
            path=result.request.paths[0],
            value=14_074_000,
            source=SourceMetadata(
                source="poll_response",
                provider=result.request.provider,
                transport="fake",
                capability_id=result.request.capability_ids[0],
            ),
            timestamp_monotonic=clock.now(),
            max_age=result.request.max_age,
        )
    )

    assert change.revision == 1
    assert store.snapshot().field(freq).value == 14_074_000


def test_model_service_queues_when_field_observation_max_age_expired_without_mark_stale() -> (
    None
):
    clock = FreshnessClock(start=100.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    store = StateStore(freshness_clock=clock)
    store.apply(_observation(freq, 14_074_000, at=clock.now(), max_age=1.0))
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)
    service = RadioStateModelService(store=store, scheduler=scheduler, clock=clock)
    clock.advance(1.1)

    result = service.ensure_fresh(
        freq,
        max_age=10.0,
        priority="user",
        reason="snapshot",
    )

    assert result.status is AcquisitionStatus.QUEUED
    assert result.fields == ()
    assert result.request is not None
    assert result.request.paths == (freq,)


def test_stale_unsolicited_field_queues_reconciliation_and_accepts_readback() -> None:
    clock = FreshnessClock(start=110.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)
    service = RadioStateModelService(store=store, scheduler=scheduler, clock=clock)

    store.apply(_observation(freq, 14_074_000, at=clock.now(), max_age=0.5))
    clock.advance(0.6)

    stale = store.mark_stale_due()
    queued = service.ensure_fresh(
        freq,
        max_age=0.5,
        priority="reconciliation",
        reason="missed-unsolicited",
    )
    reconciled = store.apply(
        _observation(freq, 14_076_000, at=clock.now(), max_age=0.5)
    )

    assert stale.changes == ()
    assert stale.reconciliation_requests[0].path == freq
    assert queued.status is AcquisitionStatus.QUEUED
    assert queued.request is not None
    assert queued.request.paths == (freq,)
    assert reconciled.revision == 2
    assert store.snapshot().field(freq).freshness is FreshnessState.FRESH
    assert store.snapshot().field(freq).value == 14_076_000


def test_ic7610_real_profile_stale_active_rit_xit_acquisition_can_send_queries() -> (
    None
):
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None
    clock = FreshnessClock(start=120.0)
    store = StateStore(freshness_clock=clock)
    paths_and_values = (
        (FieldPath.global_("slow_state", "active"), "SUB"),
        (FieldPath.global_("operator_controls", "rit_freq"), -200),
        (FieldPath.global_("tx_state", "rit_on"), True),
        (FieldPath.global_("tx_state", "rit_tx"), True),
    )
    for path, value in paths_and_values:
        store.apply(_observation(path, value, at=clock.now(), max_age=0.5))
    clock.advance(0.6)
    store.mark_stale_due()
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    service = RadioStateModelService(store=store, scheduler=scheduler, clock=clock)
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    result = service.ensure_fresh(
        tuple(path for path, _value in paths_and_values),
        max_age=0.5,
        priority="user",
        reason="rigctld.active-rit",
    )

    assert result.status is AcquisitionStatus.QUEUED
    requests = scheduler.pending_requests()
    requested_paths = {path for request in requests for path in request.paths}
    assert requested_paths >= {path for path, _value in paths_and_values}
    for request in requests:
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    assert len(sent) == 4
    assert set(sent) == {
        acquisition_query(0x07, data=b"\xd2"),
        acquisition_query(0x21, sub=0x00),
        acquisition_query(0x21, sub=0x01),
        acquisition_query(0x21, sub=0x02),
    }


def test_ic7610_real_profile_freq_mode_are_pollable_and_emit_25_26() -> None:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None
    freq_mode_paths = (
        FieldPath.active("main", "freq_mode", "freq_hz"),
        FieldPath.active("main", "freq_mode", "mode"),
        FieldPath.active("sub", "freq_mode", "freq_hz"),
        FieldPath.active("sub", "freq_mode", "mode"),
    )
    for path in freq_mode_paths:
        assert acquisition.capability_for(path).can_poll is True

    clock = FreshnessClock(start=300.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert set(freq_mode_paths) <= due_paths

    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    for request in requests:
        if not any(path in freq_mode_paths for path in request.paths):
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    assert {
        acquisition_query(0x25, selector=0),
        acquisition_query(0x25, selector=1),
        acquisition_query(0x26, selector=0),
        acquisition_query(0x26, selector=1),
    } <= set(sent)


def test_ic7610_real_profile_ptt_getter_emits_declared_read() -> None:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None

    ptt = FieldPath.global_("tx_state", "ptt")
    assert acquisition.capability_for(ptt).can_poll is True

    clock = FreshnessClock(start=700.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert ptt in due_paths

    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    assert executor.query_for_path(ptt) == acquisition_query(0x1C, sub=0x00)

    for request in requests:
        if ptt not in request.paths:
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert ptt in execution.sent_paths
        assert ptt not in execution.failed_paths
    assert acquisition_query(0x1C, sub=0x00) in sent


def test_ic7610_real_profile_att_preamp_squelch_query_for_path() -> None:
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    att = FieldPath.receiver("main", "operator_controls", "att")
    preamp = FieldPath.receiver("main", "operator_controls", "preamp")
    squelch = FieldPath.receiver("main", "operator_controls", "squelch")

    assert executor.query_for_path(att) == acquisition_query(0x11, receiver=0)
    assert executor.query_for_path(preamp) == acquisition_query(
        0x16, sub=0x02, receiver=0
    )
    assert executor.query_for_path(squelch) == acquisition_query(
        0x14, sub=0x03, receiver=0
    )


def test_ic7610_global_meter_query_for_path() -> None:
    """MOR-485: comp/Vd/Id global meters must map to 0x15 sub-reads.

    power/swr/alc already mapped; comp/vd/id were missing, so on a
    scheduler-only radio (IC-7610) they were never polled and rendered 0.
    """
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    power = FieldPath.global_("meters", "power")
    swr = FieldPath.global_("meters", "swr")
    alc = FieldPath.global_("meters", "alc")
    comp = FieldPath.global_("meters", "comp")
    vd = FieldPath.global_("meters", "vd")
    id_ = FieldPath.global_("meters", "id")

    assert executor.query_for_path(power) == acquisition_query(0x15, sub=0x11)
    assert executor.query_for_path(swr) == acquisition_query(0x15, sub=0x12)
    assert executor.query_for_path(alc) == acquisition_query(0x15, sub=0x13)
    assert executor.query_for_path(comp) == acquisition_query(0x15, sub=0x14)
    assert executor.query_for_path(vd) == acquisition_query(0x15, sub=0x15)
    assert executor.query_for_path(id_) == acquisition_query(0x15, sub=0x16)


def test_ic7610_real_profile_comp_vd_id_meters_are_enrolled_and_sent() -> None:
    """MOR-485/MOR-2540/MOR-2590: comp/vd/id are enrolled and poll.

    vd is unconditional supply telemetry: due and sent while PTT is false
    (RX). comp and id are TX-only meters (``tx_only = true`` in
    rigs/ic7610.toml: comp since MOR-2540, id since MOR-2590), so the
    scheduler gates them on PTT exactly like the IC-7300 tx_only cases:
    not due and never sent while ``tx_active`` is false, fired immediately
    once ``tx_active`` is true.
    """
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None
    comp = FieldPath.global_("meters", "comp")
    vd = FieldPath.global_("meters", "vd")
    id_ = FieldPath.global_("meters", "id")
    meter_paths = (comp, vd, id_)
    for path in meter_paths:
        assert acquisition.capability_for(path).can_poll is True

    clock = FreshnessClock(start=500.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    executor, _queries = recording_executor(get_radio_profile("IC-7610"))

    def run(
        requests: tuple[AcquisitionRequest, ...],
    ) -> tuple[list[FieldPath], list[FieldPath]]:
        sent: list[FieldPath] = []
        failed: list[FieldPath] = []
        for request in requests:
            execution = asyncio.run(
                executor.execute(request, already_sent_paths=frozenset())
            )
            sent.extend(execution.sent_paths)
            failed.extend(execution.failed_paths)
        return sent, failed

    # PTT false: vd is due and reaches sent_paths with no
    # `no_civ_query_mapping` failure; the tx_only comp and id are gated out.
    rx_requests = scheduler.due_requests(now=clock.now(), tx_active=False)
    rx_due = {path for request in rx_requests for path in request.paths}
    assert vd in rx_due
    assert comp not in rx_due
    assert id_ not in rx_due

    sent, failed = run(rx_requests)
    assert vd in sent
    assert vd not in failed
    assert comp not in sent
    assert id_ not in sent

    # PTT true: the gated comp and id cadence groups fire (their cadence
    # clocks were left untouched by the RX calls) and are sent without failure.
    tx_requests = scheduler.due_requests(now=clock.now(), tx_active=True)
    tx_due = {path for request in tx_requests for path in request.paths}
    assert {comp, id_} <= tx_due

    sent, failed = run(tx_requests)
    assert comp in sent
    assert id_ in sent
    assert comp not in failed
    assert id_ not in failed


def test_ic7610_real_profile_sub_operator_controls_query_for_path() -> None:
    """MOR-488 batch 6: SUB receiver (receiver 1) operator-control reads.

    rf_gain/af_level/squelch route through the 0x14 level subs; att/preamp
    through the non-level mappings — all with the SUB receiver byte (1).
    """
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    rf_gain = FieldPath.receiver("sub", "operator_controls", "rf_gain")
    af_level = FieldPath.receiver("sub", "operator_controls", "af_level")
    squelch = FieldPath.receiver("sub", "operator_controls", "squelch")
    att = FieldPath.receiver("sub", "operator_controls", "att")
    preamp = FieldPath.receiver("sub", "operator_controls", "preamp")

    assert executor.query_for_path(rf_gain) == acquisition_query(
        0x14, sub=0x02, receiver=1
    )
    assert executor.query_for_path(af_level) == acquisition_query(
        0x14, sub=0x01, receiver=1
    )
    assert executor.query_for_path(squelch) == acquisition_query(
        0x14, sub=0x03, receiver=1
    )
    assert executor.query_for_path(att) == acquisition_query(0x11, receiver=1)
    assert executor.query_for_path(preamp) == acquisition_query(
        0x16, sub=0x02, receiver=1
    )


def test_ic7610_real_profile_sql_att_pre_are_pollable_and_emit_reads() -> None:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None

    # MOR-2590: these paths take their acquisition-class policy.
    rf_gain = FieldPath.receiver("main", "operator_controls", "rf_gain")
    af_level = FieldPath.receiver("main", "operator_controls", "af_level")
    att = FieldPath.receiver("main", "operator_controls", "att")
    preamp = FieldPath.receiver("main", "operator_controls", "preamp")
    squelch = FieldPath.receiver("main", "operator_controls", "squelch")
    target_paths = (rf_gain, af_level, att, squelch, preamp)

    for path in target_paths:
        assert acquisition.capability_for(path).can_poll is True
        policy = acquisition.policy_for(path)
        assert policy == acquisition_policy_for_class(acquisition_class_for_path(path))

    clock = FreshnessClock(start=300.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert set(target_paths) <= due_paths

    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    for request in requests:
        if not any(path in target_paths for path in request.paths):
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    assert {
        acquisition_query(0x14, sub=0x02, receiver=0),
        acquisition_query(0x14, sub=0x01, receiver=0),
        acquisition_query(0x11, receiver=0),
        acquisition_query(0x16, sub=0x02, receiver=0),
        acquisition_query(0x14, sub=0x03, receiver=0),
    } <= set(sent)


def test_ic7610_real_profile_sub_operator_controls_pollable_and_emit_reads() -> None:
    """MOR-488 batch 6: SUB rf_gain/af_level/squelch/att/preamp are pollable."""
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None

    rf_gain = FieldPath.receiver("sub", "operator_controls", "rf_gain")
    af_level = FieldPath.receiver("sub", "operator_controls", "af_level")
    att = FieldPath.receiver("sub", "operator_controls", "att")
    preamp = FieldPath.receiver("sub", "operator_controls", "preamp")
    squelch = FieldPath.receiver("sub", "operator_controls", "squelch")
    target_paths = (rf_gain, af_level, att, squelch, preamp)

    for path in target_paths:
        assert acquisition.capability_for(path).can_poll is True
        policy = acquisition.policy_for(path)
        assert policy == acquisition_policy_for_class(acquisition_class_for_path(path))

    clock = FreshnessClock(start=300.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert set(target_paths) <= due_paths

    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    for request in requests:
        if not any(path in target_paths for path in request.paths):
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    assert {
        acquisition_query(0x14, sub=0x02, receiver=1),
        acquisition_query(0x14, sub=0x01, receiver=1),
        acquisition_query(0x11, receiver=1),
        acquisition_query(0x16, sub=0x02, receiver=1),
        acquisition_query(0x14, sub=0x03, receiver=1),
    } <= set(sent)


def test_due_polling_emits_only_pollable_cadence_fields_and_groups_by_existing_key() -> (
    None
):
    clock = FreshnessClock(start=200.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    ptt = FieldPath.global_("tx_state", "ptt")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=freq, polling=True, unsolicited_push=True),
            FieldCapability(path=mode, polling=True),
            FieldCapability(path=ptt, unsolicited_push=True),
        ),
        default_policy=AcquisitionPolicy(
            cadence_seconds=2.0,
            freshness_ttl_seconds=6.0,
        ),
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    requests = scheduler.due_requests()

    assert len(requests) == 1
    assert requests[0].paths == (freq, mode)
    assert requests[0].priority is AcquisitionPriority.BACKGROUND
    assert requests[0].reason == "policy-cadence"
    assert requests[0].acquisition_method == "poll"
    assert scheduler.pending_requests() == requests


def test_due_polling_does_not_reemit_pending_cadence_request() -> None:
    clock = FreshnessClock(start=202.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(
        profile=_profile(
            [freq],
            default_policy=AcquisitionPolicy(cadence_seconds=1.0),
        ),
        clock=clock,
    )

    first = scheduler.due_requests(now=clock.now())
    second = scheduler.due_requests(now=clock.now())

    assert len(first) == 1
    assert first[0].paths == (freq,)
    assert second == ()
    assert scheduler.pending_requests() == first


def test_due_polling_skips_unsupported_unhooked_and_unsolicited_only_fields() -> None:
    clock = FreshnessClock(start=205.0)
    supported = FieldPath.active("main", "freq_mode", "freq_hz")
    unsupported = FieldPath.global_("tx_state", "power_on")
    unhooked = FieldPath.global_("health", "state")
    unsolicited_only = FieldPath.global_("tx_state", "ptt")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=supported, polling=True),
            FieldCapability(
                path=unsupported,
                availability=FieldAvailability.UNSUPPORTED,
                diagnostic="not exposed",
            ),
            FieldCapability(path=unhooked),
            FieldCapability(path=unsolicited_only, unsolicited_push=True),
        ),
        default_policy=AcquisitionPolicy(cadence_seconds=1.0),
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    requests = scheduler.due_requests()

    assert len(requests) == 1
    assert requests[0].paths == (supported,)


def test_due_polling_skips_tx_only_cadence_group_while_not_tx_active() -> None:
    """MOR-1485: a ``tx_only`` policy must not be queried outside TX."""

    clock = FreshnessClock(start=400.0)
    power = FieldPath.global_("meters", "power")
    profile = _profile(
        [power],
        field_policies={
            power: AcquisitionPolicy(
                cadence_seconds=1.0,
                freshness_ttl_seconds=2.0,
                tx_only=True,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    requests = scheduler.due_requests(now=clock.now(), tx_active=False)

    assert requests == ()
    assert scheduler.pending_requests() == ()


def test_due_polling_emits_tx_only_cadence_group_once_tx_active() -> None:
    """MOR-1485: the same ``tx_only`` group fires once PTT is observed true."""

    clock = FreshnessClock(start=401.0)
    power = FieldPath.global_("meters", "power")
    profile = _profile(
        [power],
        field_policies={
            power: AcquisitionPolicy(
                cadence_seconds=1.0,
                freshness_ttl_seconds=2.0,
                tx_only=True,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    requests = scheduler.due_requests(now=clock.now(), tx_active=True)

    assert len(requests) == 1
    assert requests[0].paths == (power,)
    assert requests[0].reason == "policy-cadence"


def test_due_polling_tx_only_group_fires_immediately_when_tx_starts() -> None:
    """MOR-1485: skipping while RX must not delay a group once TX starts.

    Repeated RX-state ``due_requests`` calls must leave the ``tx_only``
    group's cadence clock untouched (not just deduped) -- so the very first
    call with ``tx_active=True`` fires it immediately, rather than waiting a
    fresh cadence interval measured from the TX-start timestamp.
    """

    clock = FreshnessClock(start=402.0)
    power = FieldPath.global_("meters", "power")
    profile = _profile(
        [power],
        field_policies={
            power: AcquisitionPolicy(
                cadence_seconds=1.0,
                freshness_ttl_seconds=2.0,
                tx_only=True,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    for offset in range(10):
        assert scheduler.due_requests(now=402.0 + offset, tx_active=False) == ()

    requests = scheduler.due_requests(now=411.5, tx_active=True)

    assert len(requests) == 1
    assert requests[0].paths == (power,)


def test_due_polling_tx_only_does_not_gate_non_tx_only_meter_in_same_call() -> None:
    """MOR-1485: ``tx_active=False`` only skips groups that opt into gating."""

    clock = FreshnessClock(start=403.0)
    power = FieldPath.global_("meters", "power")
    vd = FieldPath.global_("meters", "vd")
    profile = _profile(
        [power, vd],
        field_policies={
            power: AcquisitionPolicy(
                cadence_seconds=1.0,
                freshness_ttl_seconds=2.0,
                tx_only=True,
            ),
            vd: AcquisitionPolicy(
                cadence_seconds=5.0,
                freshness_ttl_seconds=10.0,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    requests = scheduler.due_requests(now=clock.now(), tx_active=False)

    assert len(requests) == 1
    assert requests[0].paths == (vd,)


def test_reconciliation_of_tx_only_field_suppressed_while_tx_inactive() -> None:
    """MOR-1531: reconciliation drain must honor ``tx_only`` like ``due_requests``.

    Reproduces the live SWR-flap loop (MOR-1525): ``mark_stale_due`` emits a
    "stale" ``ReconciliationRequest`` the moment a ``tx_only`` field (e.g.
    ``global.meters.swr``) crosses its ``freshness_ttl_seconds`` -- even
    though it was only ever observed once (an earlier TX, or a rigctld
    one-shot read). Pre-fix, ``AcquisitionScheduler.ensure_fresh`` queued
    that hint at ``RECONCILIATION`` priority with no ``tx_only`` check, and
    ``pending_requests()`` handed it straight to the poller regardless of
    ``tx_active`` -- the poller answered it, the field went FRESH again, and
    it went STALE again exactly ``freshness_ttl_seconds`` later: a
    self-sustaining poll<->decay loop in pure RX. This field is observed
    exactly once (never re-applied here), so if the fix holds it can never
    be drained and must simply stay STALE. A non-``tx_only`` field with the
    identical TTL is the control: it must keep getting reconciled normally.
    """

    clock = FreshnessClock(start=500.0)
    swr = FieldPath.global_("meters", "swr")
    vd = FieldPath.global_("meters", "vd")
    profile = _profile(
        [swr, vd],
        field_policies={
            swr: AcquisitionPolicy(
                cadence_seconds=None,
                freshness_ttl_seconds=2.0,
                tx_only=True,
            ),
            vd: AcquisitionPolicy(
                cadence_seconds=None,
                freshness_ttl_seconds=2.0,
            ),
        },
    )
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)
    service = StateFreshnessService(
        store=store, scheduler=scheduler, interval_seconds=1.0
    )

    # Both fields observed exactly once (swr as if from an earlier TX or a
    # rigctld one-shot cmd15 read); TX never happens again during the loop.
    store.apply(_observation(swr, 1, at=clock.now(), max_age=2.0))
    store.apply(_observation(vd, 130, at=clock.now(), max_age=2.0))

    saw_swr_stale_transition = False
    vd_reconciled_count = 0
    for i in range(5):
        clock.advance(2.1)
        delta = service.tick(now=clock.now())
        scheduler.due_requests(now=clock.now(), tx_active=False)
        pending = scheduler.dispatchable_requests()

        swr_requests = [
            r
            for r in pending
            if swr in r.paths and r.priority is AcquisitionPriority.RECONCILIATION
        ]
        assert swr_requests == [], (
            f"iteration {i}: tx_only field re-polled via reconciliation "
            "while TX inactive -- this is the MOR-1525 SWR-flap loop"
        )

        for transition in delta.freshness:
            if transition.path == swr and transition.current is FreshnessState.STALE:
                saw_swr_stale_transition = True

        vd_requests = [
            r
            for r in pending
            if vd in r.paths and r.priority is AcquisitionPriority.RECONCILIATION
        ]
        if vd_requests:
            vd_reconciled_count += 1
            change = store.apply(_observation(vd, 130 + i, at=clock.now(), max_age=2.0))
            scheduler.record_acquisition_result(vd_requests[0], change)

    assert saw_swr_stale_transition, (
        "decay must still publish STALE for the tx_only field even though "
        "its re-poll is suppressed (constraint 3)"
    )
    assert vd_reconciled_count >= 1, (
        "control field (non-tx_only, same TTL) must keep getting reconciled"
    )


def test_reconciliation_of_tx_only_field_still_fires_while_tx_active() -> None:
    """MOR-1531 constraint 2: TX-active reconciliation of tx_only fields is unchanged."""

    clock = FreshnessClock(start=700.0)
    swr = FieldPath.global_("meters", "swr")
    profile = _profile(
        [swr],
        field_policies={
            swr: AcquisitionPolicy(
                cadence_seconds=None,
                freshness_ttl_seconds=2.0,
                tx_only=True,
            ),
        },
    )
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)
    service = StateFreshnessService(
        store=store, scheduler=scheduler, interval_seconds=1.0
    )

    store.apply(_observation(swr, 1, at=clock.now(), max_age=2.0))

    clock.advance(2.1)
    delta = service.tick(now=clock.now())
    scheduler.due_requests(now=clock.now(), tx_active=True)
    pending = scheduler.dispatchable_requests()

    assert delta.reconciliation_requests
    assert any(
        swr in r.paths and r.priority is AcquisitionPriority.RECONCILIATION
        for r in pending
    ), "reconciliation of a tx_only field must still fire while TX is active"


def test_reconciliation_queued_during_tx_but_drained_after_dekey_is_deferred_not_lost() -> (
    None
):
    """MOR-1531 constraint 1: drain-time consistency, not enqueue-time.

    A ``RECONCILIATION`` request enqueued while the scheduler's cached
    ``tx_active`` was True (from the same drain cycle's ``due_requests``
    call) must not fire on the immediately following drain if TX has ended
    by then -- the gate reads ``tx_active`` at drain time, not whatever was
    true when the request was queued. It also must not be permanently
    dropped: once TX resumes, the same still-queued request fires on the
    very next drain.
    """

    clock = FreshnessClock(start=600.0)
    swr = FieldPath.global_("meters", "swr")
    profile = _profile(
        [swr],
        field_policies={
            swr: AcquisitionPolicy(
                cadence_seconds=None,
                freshness_ttl_seconds=2.0,
                tx_only=True,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    # Drain cycle #1: TX active -> due_requests caches tx_active=True, then a
    # stale-reconciliation hint arrives (as StateFreshnessService would emit
    # it) while that cached value is still True.
    scheduler.due_requests(now=clock.now(), tx_active=True)
    result = scheduler.ensure_fresh(
        swr,
        max_age=2.0,
        priority=AcquisitionPriority.RECONCILIATION,
        reason="stale",
    )
    assert result.status is AcquisitionStatus.QUEUED

    # TX ends before the next drain reads dispatchable_requests().
    clock.advance(0.1)
    scheduler.due_requests(now=clock.now(), tx_active=False)
    assert scheduler.dispatchable_requests() == (), (
        "a reconciliation queued during TX must not fire once drained after de-key"
    )
    # It is not lost either -- pending_requests() (unfiltered, MOR-1533)
    # still finds it, so an in-flight answer can still be credited.
    assert len(scheduler.pending_requests()) == 1

    # TX resumes: the same still-queued request must fire -- not lost.
    clock.advance(0.1)
    scheduler.due_requests(now=clock.now(), tx_active=True)
    resumed = scheduler.dispatchable_requests()
    assert len(resumed) == 1
    assert resumed[0].paths == (swr,)
    assert resumed[0].priority is AcquisitionPriority.RECONCILIATION


def test_user_priority_read_of_tx_only_field_is_never_gated_by_tx_active() -> None:
    """MOR-1532 acceptance note: rigctld's own USER-priority reads (e.g. its
    ``l SWR`` one-shot) must stay ungated by the MOR-1531 tx_active gate --
    only the automatic RECONCILIATION-priority hint is in scope for it (see
    ``AcquisitionPolicy.tx_only``'s docstring and
    ``dispatchable_requests()``'s docstring).
    """

    clock = FreshnessClock(start=800.0)
    swr = FieldPath.global_("meters", "swr")
    profile = _profile(
        [swr],
        field_policies={
            swr: AcquisitionPolicy(
                cadence_seconds=None,
                freshness_ttl_seconds=2.0,
                tx_only=True,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)
    scheduler.due_requests(now=clock.now(), tx_active=False)

    result = scheduler.ensure_fresh(
        swr,
        max_age=2.0,
        priority=AcquisitionPriority.USER,
        reason="rigctld.get_level",
    )

    assert result.status is AcquisitionStatus.QUEUED
    dispatchable = scheduler.dispatchable_requests()
    assert len(dispatchable) == 1
    assert dispatchable[0].priority is AcquisitionPriority.USER


def test_prime_unobserved_queues_background_read_for_never_observed_policy_field() -> (
    None
):
    clock = FreshnessClock(start=300.0)
    mic_gain = FieldPath.global_("operator_controls", "mic_gain")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=mic_gain, command_response_observable=True),
        ),
        field_policies={
            mic_gain: AcquisitionPolicy(
                cadence_seconds=15.0, freshness_ttl_seconds=25.0
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    queued = scheduler.prime_unobserved(observed_paths=())

    assert len(queued) == 1
    assert queued[0].paths == (mic_gain,)
    assert queued[0].priority is AcquisitionPriority.BACKGROUND
    assert queued[0].reason == "prime-unobserved"
    assert queued[0].acquisition_method == "command_response"
    assert queued[0].max_age == 25.0
    assert scheduler.pending_requests() == queued


def test_prime_unobserved_skips_already_observed_field() -> None:
    clock = FreshnessClock(start=301.0)
    mic_gain = FieldPath.global_("operator_controls", "mic_gain")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=mic_gain, command_response_observable=True),
        ),
        field_policies={
            mic_gain: AcquisitionPolicy(
                cadence_seconds=15.0, freshness_ttl_seconds=25.0
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    queued = scheduler.prime_unobserved(observed_paths=(mic_gain,))

    assert queued == ()
    assert scheduler.pending_requests() == ()


def test_prime_unobserved_does_not_touch_fields_without_explicit_policy_override() -> (
    None
):
    clock = FreshnessClock(start=302.0)
    unlisted = FieldPath.global_("operator_controls", "squelch")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=unlisted, command_response_observable=True),
        ),
        default_policy=AcquisitionPolicy(
            cadence_seconds=5.0, freshness_ttl_seconds=15.0
        ),
        # Deliberately no explicit `field_policies` entry for `unlisted` — the
        # prime pass only catches up fields with an explicit policy override
        # (MOR-1490 scope: mechanism only, not blanket priming of every field
        # that merely falls back to the profile default).
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    queued = scheduler.prime_unobserved(observed_paths=())

    assert queued == ()
    assert scheduler.pending_requests() == ()


def test_prime_unobserved_skips_unsupported_and_hookless_fields() -> None:
    clock = FreshnessClock(start=303.0)
    unsupported = FieldPath.global_("tx_state", "power_on")
    unhooked = FieldPath.global_("health", "state")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(
                path=unsupported,
                availability=FieldAvailability.UNSUPPORTED,
                diagnostic="not exposed",
            ),
            FieldCapability(path=unhooked),
        ),
        field_policies={
            unsupported: AcquisitionPolicy(freshness_ttl_seconds=10.0),
            unhooked: AcquisitionPolicy(freshness_ttl_seconds=10.0),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    queued = scheduler.prime_unobserved(observed_paths=())

    assert queued == ()
    assert scheduler.pending_requests() == ()


def test_prime_unobserved_deduplicates_requests_for_coalesced_fields() -> None:
    """MOR-1490 review R2, Finding 3: return contract for shared-policy groups.

    Two policy fields that map to the same internal request key (identical
    scope/family/receiver/slot/acquisition-method/policy) coalesce into ONE
    ``AcquisitionRequest`` carrying both paths. ``prime_unobserved`` must
    return that request once, not once per field it queued — a caller
    counting "how many reads got sent" from a raw per-call queue list would
    otherwise double count.
    """

    clock = FreshnessClock(start=304.0)
    mic_gain = FieldPath.global_("operator_controls", "mic_gain")
    cw_pitch = FieldPath.global_("operator_controls", "cw_pitch")
    shared_policy = AcquisitionPolicy(cadence_seconds=15.0, freshness_ttl_seconds=25.0)
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=mic_gain, command_response_observable=True),
            FieldCapability(path=cw_pitch, command_response_observable=True),
        ),
        field_policies={
            mic_gain: shared_policy,
            cw_pitch: shared_policy,
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    queued = scheduler.prime_unobserved(observed_paths=())

    assert len(queued) == 1
    assert set(queued[0].paths) == {mic_gain, cw_pitch}
    assert len({request.id for request in queued}) == len(queued)


def test_prime_unobserved_caps_new_paths_and_next_call_queues_the_rest() -> None:
    """MOR-1490 review R2, Finding 4: bounded burst per invocation.

    With more unobserved policy fields than the burst cap, one call queues
    only the cap's worth of NEW paths; the remaining fields are left
    untouched (not deferred, not failed) so a later call — in production the
    next bounded re-derivation — picks them up.
    """

    clock = FreshnessClock(start=305.0)
    paths = [FieldPath.global_("operator_controls", f"field_{i}") for i in range(7)]
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=tuple(
            FieldCapability(path=path, command_response_observable=True)
            for path in paths
        ),
        field_policies={
            # Distinct policy per path so none of these coalesce into a
            # shared request — keeps the per-call path count unambiguous.
            path: AcquisitionPolicy(
                cadence_seconds=15.0 + index, freshness_ttl_seconds=25.0
            )
            for index, path in enumerate(paths)
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    first = scheduler.prime_unobserved(observed_paths=())
    first_paths = {path for request in first for path in request.paths}
    assert len(first_paths) == 5

    second = scheduler.prime_unobserved(observed_paths=())
    second_paths = {path for request in second for path in request.paths}
    # The first 5 paths already have an outstanding (unanswered) request and
    # are skipped, not re-queued — so the second call reaches exactly the
    # remaining, never-attempted paths.
    assert second_paths == set(paths) - first_paths
    assert first_paths | second_paths == set(paths)


def test_prime_unobserved_skips_pollable_cadence_owned_fields() -> None:
    """MOR-1490 review R3: don't compete with due_requests() for the same key.

    A field_policies override doesn't mean the field is unpolled. If the
    capability is pollable and the resolved policy carries a
    cadence_seconds, due_requests() already owns this path through its
    normal cadence group. Priming it here queues a request under the same
    _AcquisitionRequestKey that _due_poll_groups() checks — and that method
    skips the WHOLE group, not just this path, the instant the key is
    already pending. On the real IC-7300 profile this measurably delayed
    anti_vox_gain's first observation from t=0 to t=+15s, because it shares
    a cadence key with three other primed gain fields. prime_unobserved()
    must leave polling-owned fields alone entirely.
    """

    clock = FreshnessClock(start=306.0)
    mic_gain = FieldPath.global_("operator_controls", "mic_gain")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(FieldCapability(path=mic_gain, polling=True),),
        field_policies={
            mic_gain: AcquisitionPolicy(
                cadence_seconds=15.0, freshness_ttl_seconds=25.0
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    queued = scheduler.prime_unobserved(observed_paths=())

    assert queued == ()
    assert scheduler.pending_requests() == ()


def test_state_freshness_service_primes_once_then_reconciliation_cadence_resumes() -> (
    None
):
    clock = FreshnessClock(start=310.0)
    mic_gain = FieldPath.global_("operator_controls", "mic_gain")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=mic_gain, command_response_observable=True),
        ),
        field_policies={
            mic_gain: AcquisitionPolicy(
                cadence_seconds=15.0, freshness_ttl_seconds=25.0
            ),
        },
    )
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)
    service = StateFreshnessService(
        store=store, scheduler=scheduler, interval_seconds=1.0
    )

    delta = service.tick(now=clock.now())

    primed = scheduler.pending_requests()
    assert len(primed) == 1
    assert primed[0].reason == "prime-unobserved"
    assert primed[0].priority is AcquisitionPriority.BACKGROUND
    assert delta.reconciliation_requests == ()

    # Radio answers the primed read; production credits it the same way a
    # normal acquisition result is credited.
    change = store.apply(_observation(mic_gain, 40, at=clock.now(), max_age=25.0))
    scheduler.record_acquisition_result(primed[0], change)
    assert scheduler.pending_requests() == ()

    # Advance past the field's max_age: ordinary stale-refresh cadence now
    # owns this field exactly like any other observed field.
    clock.advance(25.1)
    delta2 = service.tick(now=clock.now())

    assert delta2.reconciliation_requests[0].path == mic_gain
    reconciled = scheduler.pending_requests()
    assert len(reconciled) == 1
    assert reconciled[0].reason == "stale"
    assert reconciled[0].priority is AcquisitionPriority.RECONCILIATION


def test_state_freshness_service_reprimes_unobserved_field_on_adaptive_interval() -> (
    None
):
    """MOR-1490 review R2, Finding 1 + MOR-1501 adaptive pacing.

    Replaces the old "primes exactly once, ever" expectation. A boolean
    latch meant a single dropped prime read stranded the field at
    ``UNKNOWN`` until process restart — reconnects don't rebuild the
    scheduler/service, so nothing ever re-armed the flag. The fix re-derives
    the never-observed set at a bounded interval — and MOR-1501 makes that
    interval adaptive: :data:`StateFreshnessService.
    PRIME_ADAPTIVE_INTERVAL_SECONDS` (5s) while any explicit
    ``field_policies`` field is still unobserved, backing off to
    :data:`StateFreshnessService.PRIME_REDERIVE_INTERVAL_SECONDS` (30s) only
    once the never-observed set has genuinely emptied (see the companion
    backoff test below):

    - no re-prime while inside the fast window;
    - a re-prime once the fast window elapses, as long as the field is
      still unobserved;
    - no re-prime once the field has been observed (self-extinguishing).

    Ticks use a deliberately unaligned 1.3s spacing — not an exact divisor
    of the 5.0s adaptive interval, per the #2422 review R3 lesson that a
    tick cadence divisible into the window under test can mask off-by-one
    boundary bugs — so the boundary crossing below is real arithmetic, not
    a tick landing exactly on the edge by construction.
    """

    clock = FreshnessClock(start=320.0)
    mic_gain = FieldPath.global_("operator_controls", "mic_gain")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=mic_gain, command_response_observable=True),
        ),
        field_policies={
            mic_gain: AcquisitionPolicy(
                cadence_seconds=15.0, freshness_ttl_seconds=25.0
            ),
        },
    )
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)
    service = StateFreshnessService(
        store=store, scheduler=scheduler, interval_seconds=1.0
    )
    fast_interval = StateFreshnessService.PRIME_ADAPTIVE_INTERVAL_SECONDS
    assert fast_interval == 5.0

    service.tick(now=clock.now())
    primed = scheduler.pending_requests()
    assert len(primed) == 1
    assert primed[0].reason == "prime-unobserved"

    # The radio never answers this first prime. Once the caller reports the
    # (real, unhealthy) timeout, the scheduler drops the request outright —
    # this field has no cadence-driven retry (mic_gain here is
    # command-response-only), so no automatic requeue happens. That IS the
    # existing backoff idiom for non-cadence fields (see
    # AcquisitionScheduler.record_acquisition_failure); priming must not
    # invent a bespoke retry loop on top of it — the bounded re-derivation
    # below is what eventually catches this field back up.
    scheduler.record_acquisition_failure(
        primed[0],
        reason="acquisition_request_timeout",
        now=clock.now(),
        link_healthy=False,
    )
    assert scheduler.pending_requests() == ()

    # Inside the fast re-derivation window: no re-prime yet.
    tick_step = 1.3
    elapsed = 0.0
    while elapsed + tick_step < fast_interval:
        clock.advance(tick_step)
        elapsed += tick_step
        service.tick(now=clock.now())
        assert scheduler.pending_requests() == (), (
            f"re-primed early at elapsed={elapsed:.2f}s < {fast_interval}s"
        )

    # This tick crosses the fast-interval boundary: the still-unobserved
    # field gets re-primed.
    clock.advance(tick_step)
    service.tick(now=clock.now())
    reprimed = scheduler.pending_requests()
    assert len(reprimed) == 1
    assert reprimed[0].reason == "prime-unobserved"

    # The radio answers this time — the field becomes observed.
    change = store.apply(_observation(mic_gain, 40, at=clock.now(), max_age=25.0))
    scheduler.record_acquisition_result(reprimed[0], change)
    assert scheduler.pending_requests() == ()

    # Advance past another full fast window. The field is now observed, so
    # prime_unobserved must self-extinguish for it — no "prime-unobserved"
    # request should reappear (any ordinary stale-refresh reconciliation the
    # freshness decay independently schedules is a separate, expected
    # mechanism and is not asserted against here).
    clock.advance(fast_interval)
    service.tick(now=clock.now())
    assert all(
        request.reason != "prime-unobserved" for request in scheduler.pending_requests()
    )


def test_state_freshness_service_backs_off_to_slow_interval_once_set_empties() -> None:
    """MOR-1501: back off from the fast to the slow re-derivation interval.

    Once every explicit ``field_policies`` field has been observed, the
    never-observed set is empty and re-checking every
    :data:`StateFreshnessService.PRIME_ADAPTIVE_INTERVAL_SECONDS` (5s) would
    cost a ``store.snapshot()`` + ``field_policies`` scan forever for no
    benefit. The service must schedule its NEXT re-derivation using
    :data:`StateFreshnessService.PRIME_REDERIVE_INTERVAL_SECONDS` (30s)
    instead. Observable behavior (no spurious "prime-unobserved" request)
    is identical for either interval once the field is genuinely observed,
    so the only way to actually distinguish "backed off" from "still on the
    fast cadence" is the scheduled deadline itself — checked directly here.
    """

    clock = FreshnessClock(start=500.0)
    mic_gain = FieldPath.global_("operator_controls", "mic_gain")
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=(
            FieldCapability(path=mic_gain, command_response_observable=True),
        ),
        field_policies={
            mic_gain: AcquisitionPolicy(
                cadence_seconds=15.0, freshness_ttl_seconds=25.0
            ),
        },
    )
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)
    service = StateFreshnessService(
        store=store, scheduler=scheduler, interval_seconds=1.0
    )
    fast_interval = StateFreshnessService.PRIME_ADAPTIVE_INTERVAL_SECONDS
    slow_interval = StateFreshnessService.PRIME_REDERIVE_INTERVAL_SECONDS
    assert slow_interval > fast_interval

    service.tick(now=clock.now())
    primed = scheduler.pending_requests()
    assert len(primed) == 1

    # The radio answers immediately — the never-observed set empties.
    change = store.apply(_observation(mic_gain, 40, at=clock.now(), max_age=25.0))
    scheduler.record_acquisition_result(primed[0], change)
    assert scheduler.pending_requests() == ()

    # Unaligned advance past the fast interval only (see the companion
    # adaptive-reprime test's docstring for why not an exact multiple).
    clock.advance(fast_interval + 0.3)
    service.tick(now=clock.now())
    assert all(
        request.reason != "prime-unobserved" for request in scheduler.pending_requests()
    )
    assert service._next_prime_monotonic == pytest.approx(  # noqa: SLF001
        clock.now() + slow_interval
    )


def test_prime_unobserved_round_robin_cursor_reaches_fields_behind_dead_leaders() -> (
    None
):
    """MOR-1501, A1 from #2415's review: round-robin ``_prime_cursor``.

    Five PERMANENTLY unanswerable "leader" fields sit ahead of two healthy
    fields in ``field_policies`` declaration order — exactly matching the
    burst cap (``_PRIME_UNOBSERVED_BURST_LIMIT`` == 5). Without a
    round-robin cursor, ``prime_unobserved`` always rescans from index 0:
    each call re-queues the same 5 dead leaders (freed back to eligible by
    ``record_acquisition_failure`` the instant they fail — the exact R3
    re-drop cycle) and the loop never reaches the healthy fields behind
    them — permanent starvation. With the cursor rotating past whatever it
    scanned, the healthy fields must get primed within a small, bounded
    number of invocations.
    """

    clock = FreshnessClock(start=700.0)
    leaders = [
        FieldPath.global_("operator_controls", f"dead_leader_{i}") for i in range(5)
    ]
    healthy = [FieldPath.global_("operator_controls", f"healthy_{i}") for i in range(2)]
    all_paths = leaders + healthy
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=tuple(
            FieldCapability(path=path, command_response_observable=True)
            for path in all_paths
        ),
        field_policies={
            # Distinct policy per path so none of these coalesce — keeps
            # the per-call path accounting unambiguous.
            path: AcquisitionPolicy(
                cadence_seconds=15.0 + index, freshness_ttl_seconds=25.0
            )
            for index, path in enumerate(all_paths)
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    healthy_set = set(healthy)
    leader_set = set(leaders)
    seen_healthy: set[FieldPath] = set()
    max_invocations = 3
    for _ in range(max_invocations):
        queued = scheduler.prime_unobserved(observed_paths=())
        queued_paths = {path for request in queued for path in request.paths}
        seen_healthy |= queued_paths & healthy_set
        if seen_healthy == healthy_set:
            break
        for request in queued:
            if set(request.paths) & leader_set:
                scheduler.record_acquisition_failure(
                    request,
                    reason="acquisition_request_timeout",
                    now=clock.now(),
                    link_healthy=False,
                )

    assert seen_healthy == healthy_set, (
        f"healthy fields never primed within {max_invocations} invocations "
        "— round-robin cursor is not rotating past dead leaders"
    )


def test_state_freshness_service_dead_link_reprime_rate_stays_bounded() -> None:
    """MOR-1501 R3 lesson: shortening the re-derivation interval from 30s to
    5s makes a fully dead link get re-drop-cycled ~6x more often — a REAL
    increase in wire-write attempts (every ``pending_requests()`` entry is
    later drained by a real backend executor performing an actual
    ``send_query`` write), not a free retry. This must stay BOUNDED — at
    most the burst cap's worth of new attempts per adaptive-interval window
    — not grow without bound across ticks.
    """

    clock = FreshnessClock(start=900.0)
    dead_paths = [FieldPath.global_("operator_controls", f"dead_{i}") for i in range(5)]
    profile = RadioAcquisitionProfile(
        provider="test_provider",
        capabilities=tuple(
            FieldCapability(path=path, command_response_observable=True)
            for path in dead_paths
        ),
        field_policies={
            path: AcquisitionPolicy(
                cadence_seconds=15.0 + index, freshness_ttl_seconds=25.0
            )
            for index, path in enumerate(dead_paths)
        },
    )
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)
    service = StateFreshnessService(
        store=store, scheduler=scheduler, interval_seconds=1.0
    )
    fast_interval = StateFreshnessService.PRIME_ADAPTIVE_INTERVAL_SECONDS

    windows = 6
    total_attempts = 0
    for _ in range(windows):
        service.tick(now=clock.now())
        pending = scheduler.pending_requests()
        # Never more outstanding than the burst cap — no unbounded growth.
        assert len(pending) <= 5
        total_attempts += len(pending)
        for request in pending:
            scheduler.record_acquisition_failure(
                request,
                reason="acquisition_request_timeout",
                now=clock.now(),
                link_healthy=False,
            )
        assert scheduler.pending_requests() == ()
        clock.advance(fast_interval + 0.1)

    # Every window on this fully-dead, always-failing link re-attempts
    # exactly the burst cap's worth — 5 attempts * 6 windows here — not
    # more (bounded rate), and not fewer (the mechanism keeps trying, which
    # is the whole point of the fast adaptive interval).
    assert total_attempts == 5 * windows


def test_state_freshness_service_ic7300_non_polling_populate_completes_within_25s() -> (
    None
):
    """MOR-1501 acceptance criterion.

    Simulates the real IC-7300 acquisition profile's non-polling
    ``field_policies`` fields populating from a cold connect (empty store).
    Before adaptive pacing, the flat 30s re-derivation interval combined
    with the unchanged 5-field burst cap gave this profile a ~120s tail
    (five 5-field-capped waves, 30s apart), even though each field's true
    CI-V round-trip cost is ~1.1s — the interval, not the serial link, was
    the bottleneck. This drives the scheduler/service pair directly (no real
    transport), answering every primed request as soon as it is queued —
    the "best case" the acceptance criterion is stated against; real serial
    latency (~1.1s/field) is much smaller than the 5s window and does not
    change which wave a field lands in.
    """

    acquisition_profile = get_radio_profile("IC-7300")
    acquisition = acquisition_profile.state_acquisition
    assert acquisition is not None

    non_polling_paths = frozenset(
        path
        for path in acquisition.field_policies
        if not acquisition.capability_for(path).can_poll
    )
    apf_path = FieldPath.receiver("main", "operator_controls", "audio_peak_filter")
    nb_level_path = FieldPath.receiver("main", "operator_controls", "nb_level")
    # Measured baseline this ticket's motivation is stated against
    # (MOR-1501) — guards against silent membership drift changing the
    # shape of this regression test without anyone noticing. MOR-2144 removes
    # only the unsupported APF path; the supported NB level stays scheduled.
    # MOR-2234 adds tone_freq/tsql_freq, taking the count from 22 to 24.
    # MOR-2425 adds filter_num/data_mode (R36b: previously declared
    # command_response_observable with no field_policies entry, so they could
    # never be primed), taking the count from 24 to 26, and then moves the ten
    # panel knobs onto a 5.0s cadence (R46), which drops them out of this
    # non-polling set and takes the count from 26 to 16. MOR-2593 deletes
    # their entries: ``nb_level`` is cadence-polled by its class policy.
    assert apf_path not in acquisition.field_policies
    assert nb_level_path not in acquisition.field_policies
    assert acquisition.capability_for(nb_level_path).can_poll is True
    assert nb_level_path not in non_polling_paths
    assert len(non_polling_paths) == 16

    clock = FreshnessClock(start=2000.0)
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    service = StateFreshnessService(
        store=store, scheduler=scheduler, interval_seconds=0.05
    )

    observed_at: dict[FieldPath, float] = {}
    tick_step = 1.0
    elapsed = 0.0
    # Bound the simulation comfortably past the ~25s target so a real
    # regression fails the assertion below instead of looping forever.
    while elapsed <= 40.0 and len(observed_at) < len(non_polling_paths):
        service.tick(now=clock.now())
        for request in scheduler.pending_requests():
            relevant = [path for path in request.paths if path in non_polling_paths]
            if not relevant:
                continue
            last_change = None
            for path in relevant:
                last_change = store.apply(
                    _observation(
                        path, "primed", at=clock.now(), max_age=request.max_age
                    )
                )
                observed_at.setdefault(path, elapsed)
            assert last_change is not None
            scheduler.record_acquisition_result(request, last_change)
        clock.advance(tick_step)
        elapsed += tick_step

    missing = non_polling_paths - observed_at.keys()
    assert not missing, (
        f"never observed within simulation window: {sorted(str(p) for p in missing)}"
    )
    assert max(observed_at.values()) <= 25.0, (
        f"slowest field observed at {max(observed_at.values())}s, target <=25s"
    )


def test_unchanged_acquisition_result_decays_cadence_exponentially_and_caps() -> None:
    # MOR-2540: the declared max_cadence_seconds (6.0) exceeds TTL / 2 (5.0),
    # so the decayed cadence caps at the freshness limit, not the declared
    # ceiling. 2.0 -> 4.0 -> 5.0 (5.0 = min(8.0, 10.0 / 2)).
    clock = FreshnessClock(start=210.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    policy = AcquisitionPolicy(
        cadence_seconds=2.0,
        freshness_ttl_seconds=10.0,
        adaptive_decay=AdaptiveDecayPolicy(
            enabled=True,
            idle_multiplier=2.0,
            max_cadence_seconds=6.0,
        ),
    )
    scheduler = AcquisitionScheduler(
        profile=_profile([freq], field_policies={freq: policy}),
        clock=clock,
    )

    first = scheduler.due_requests()[0]
    scheduler.record_acquisition_result(first, _changeset(at=clock.now()))

    diagnostics = scheduler.diagnostics()
    assert diagnostics["cadenceByPath"][str(freq)]["currentCadenceSeconds"] == 4.0
    assert diagnostics["cadenceByPath"][str(freq)]["nextDueMonotonic"] == 214.0
    clock.advance(3.9)
    assert scheduler.due_requests() == ()
    clock.advance(0.1)

    second = scheduler.due_requests()[0]
    scheduler.record_acquisition_result(second, _changeset(at=clock.now()))

    diagnostics = scheduler.diagnostics()
    assert diagnostics["cadenceByPath"][str(freq)]["currentCadenceSeconds"] == 5.0
    assert diagnostics["cadenceByPath"][str(freq)]["nextDueMonotonic"] == 219.0


def test_idle_field_decay_never_exceeds_half_its_ttl() -> None:
    # MOR-2540: an idle field with adaptive decay enabled and a 2.0 s TTL must
    # widen its cadence only up to TTL / 2 (1.0 s), even though the profile
    # declares a 30 s decay ceiling. 0.25 -> 0.5 -> 1.0, then pinned at 1.0.
    clock = FreshnessClock(start=200.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    policy = AcquisitionPolicy(
        cadence_seconds=0.25,
        freshness_ttl_seconds=2.0,
        adaptive_decay=AdaptiveDecayPolicy(
            enabled=True,
            idle_multiplier=2.0,
            max_cadence_seconds=30.0,
        ),
    )
    scheduler = AcquisitionScheduler(
        profile=_profile([freq], field_policies={freq: policy}),
        clock=clock,
    )

    seen: list[float] = []
    for _ in range(4):
        request = scheduler.due_requests()[0]
        scheduler.record_acquisition_result(request, _changeset(at=clock.now()))
        cadence = scheduler.diagnostics()["cadenceByPath"][str(freq)][
            "currentCadenceSeconds"
        ]
        seen.append(cadence)
        clock.advance(cadence)

    assert seen == [0.5, 1.0, 1.0, 1.0]


def test_decay_clamp_holds_for_a_non_freq_hz_path() -> None:
    # MOR-2540 (review): the TTL/2 clamp must apply to every field, not just
    # freq_hz. Drive it on ``freq_mode.mode`` and assert the decayed cadence
    # stops at TTL / 2 the same way.
    clock = FreshnessClock(start=260.0)
    mode = FieldPath.active("main", "freq_mode", "mode")
    policy = AcquisitionPolicy(
        cadence_seconds=0.25,
        freshness_ttl_seconds=2.0,
        adaptive_decay=AdaptiveDecayPolicy(
            enabled=True,
            idle_multiplier=2.0,
            max_cadence_seconds=30.0,
        ),
    )
    scheduler = AcquisitionScheduler(
        profile=_profile([mode], field_policies={mode: policy}),
        clock=clock,
    )

    seen: list[float] = []
    for _ in range(4):
        request = scheduler.due_requests()[0]
        scheduler.record_acquisition_result(request, _changeset(at=clock.now()))
        cadence = scheduler.diagnostics()["cadenceByPath"][str(mode)][
            "currentCadenceSeconds"
        ]
        seen.append(cadence)
        clock.advance(cadence)

    assert seen == [0.5, 1.0, 1.0, 1.0]


def test_base_cadence_floor_never_speeds_up_a_slow_declared_field() -> None:
    # MOR-2540 (review): a field whose declared base cadence already exceeds
    # TTL / 2 is slow by declaration, not by decay. The TTL/2 clamp must never
    # pull the cadence below the base cadence (that would silently "speed up"
    # the field). Here base 3.0 s > TTL / 2 (2.5 s), so an idle read keeps
    # 3.0 s instead of clamping to 2.5 s. Remove the floor and this test goes
    # red: the cadence would read 2.5 s.
    clock = FreshnessClock(start=320.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    policy = AcquisitionPolicy(
        cadence_seconds=3.0,
        freshness_ttl_seconds=5.0,
        adaptive_decay=AdaptiveDecayPolicy(
            enabled=True,
            idle_multiplier=2.0,
            max_cadence_seconds=30.0,
        ),
    )
    scheduler = AcquisitionScheduler(
        profile=_profile([freq], field_policies={freq: policy}),
        clock=clock,
    )

    seen: list[float] = []
    for _ in range(3):
        request = scheduler.due_requests()[0]
        scheduler.record_acquisition_result(request, _changeset(at=clock.now()))
        cadence = scheduler.diagnostics()["cadenceByPath"][str(freq)][
            "currentCadenceSeconds"
        ]
        seen.append(cadence)
        clock.advance(cadence)

    assert seen == [3.0, 3.0, 3.0]
    assert all(3.0 <= c <= 30.0 for c in seen)


def test_healthy_link_timeout_does_not_count_or_decay_cadence() -> None:
    # MOR-874: an acquisition_request_timeout reported while the transport is
    # healthy is a false timeout — the radio answered, the deadline raced. It
    # must not be counted as a failure, must not drop the pending request, and
    # must not advance/decay the freq_mode cadence toward the 30 s ceiling.
    clock = FreshnessClock(start=300.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    policy = AcquisitionPolicy(
        cadence_seconds=2.0,
        freshness_ttl_seconds=10.0,
        adaptive_decay=AdaptiveDecayPolicy(
            enabled=True,
            idle_multiplier=2.0,
            max_cadence_seconds=30.0,
        ),
    )
    scheduler = AcquisitionScheduler(
        profile=_profile([freq], field_policies={freq: policy}),
        clock=clock,
    )

    request = scheduler.due_requests()[0]
    scheduler.record_acquisition_failure(
        request,
        reason="acquisition_request_timeout",
        now=clock.now(),
        link_healthy=True,
    )

    diagnostics = scheduler.diagnostics()
    # No failure counted, request still pending, cadence pinned at base 2.0 s.
    assert diagnostics["failedRequestCount"] == 0
    assert "acquisition_request_timeout" not in diagnostics["failureCountByReason"]
    assert scheduler.pending_requests()[0].id == request.id
    assert diagnostics["cadenceByPath"][str(freq)]["currentCadenceSeconds"] == 2.0


def test_unhealthy_link_timeout_is_counted_and_drops_pending_request() -> None:
    # MOR-874 (negative case): a real timeout (link NOT healthy) is still a
    # terminal failure that is counted and clears the pending request.
    clock = FreshnessClock(start=400.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    policy = AcquisitionPolicy(cadence_seconds=2.0, freshness_ttl_seconds=10.0)
    scheduler = AcquisitionScheduler(
        profile=_profile([freq], default_policy=policy),
        clock=clock,
    )

    request = scheduler.due_requests()[0]
    scheduler.record_acquisition_failure(
        request,
        reason="acquisition_request_timeout",
        now=clock.now(),
        link_healthy=False,
    )

    diagnostics = scheduler.diagnostics()
    assert diagnostics["failedRequestCount"] == 1
    assert diagnostics["failureCountByReason"]["acquisition_request_timeout"] == 1
    assert scheduler.pending_requests() == ()


def test_first_terminal_timeout_expedites_retry_second_waits_cadence() -> None:
    # MOR-2614: the FIRST consecutive terminal timeout of a key keeps the
    # interrupted cadence clock (retry on the next drain pass); the SECOND
    # consecutive timeout of the same key re-arms next_due one cadence out.
    clock = FreshnessClock(start=500.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    policy = AcquisitionPolicy(cadence_seconds=2.0, freshness_ttl_seconds=10.0)
    scheduler = AcquisitionScheduler(
        profile=_profile([freq], field_policies={freq: policy}),
        clock=clock,
    )

    first = scheduler.due_requests(now=clock.now())[0]
    scheduler.record_acquisition_failure(
        first,
        reason="acquisition_request_timeout",
        now=clock.now(),
        link_healthy=False,
    )
    # Interrupted clock kept: due again immediately.
    assert scheduler.pending_requests() == ()
    assert scheduler.due_requests(now=clock.now())[0].paths == (freq,)

    second = scheduler.pending_requests()[0]
    scheduler.record_acquisition_failure(
        second,
        reason="acquisition_request_timeout",
        now=clock.now(),
        link_healthy=False,
    )
    # Second consecutive timeout: next due one cadence out, not immediate.
    # The failed request is dropped; nothing is due until the clock runs.
    assert scheduler.pending_requests() == ()
    assert scheduler.due_requests(now=clock.now()) == ()
    clock.advance(1.9)
    assert scheduler.due_requests(now=clock.now()) == ()
    clock.advance(0.1)
    assert scheduler.due_requests(now=clock.now())[0].paths == (freq,)


def test_non_timeout_failure_waits_one_cadence() -> None:
    # MOR-2614 (retry-storm guard): a deterministic failure — an executor
    # error, a refused query, a dropped send — must NOT be re-dispatched on
    # the next drain pass. Only a terminal timeout expedites its first
    # retry; every other reason keeps now + cadence.
    clock = FreshnessClock(start=600.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    policy = AcquisitionPolicy(cadence_seconds=2.0, freshness_ttl_seconds=10.0)
    scheduler = AcquisitionScheduler(
        profile=_profile([freq], field_policies={freq: policy}),
        clock=clock,
    )

    first = scheduler.due_requests(now=clock.now())[0]
    scheduler.record_acquisition_failure(
        first,
        reason="acquisition_executor_error",
        now=clock.now(),
    )
    # The failed request is dropped; nothing is due until the clock runs.
    assert scheduler.pending_requests() == ()
    assert scheduler.due_requests(now=clock.now()) == ()
    clock.advance(1.9)
    assert scheduler.due_requests(now=clock.now()) == ()
    clock.advance(0.1)
    assert scheduler.due_requests(now=clock.now())[0].paths == (freq,)


def test_success_resets_consecutive_timeout_streak() -> None:
    # MOR-2614: a completed acquisition breaks the key's consecutive-timeout
    # run — the next terminal timeout expedites its retry again.
    clock = FreshnessClock(start=700.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    policy = AcquisitionPolicy(cadence_seconds=2.0, freshness_ttl_seconds=10.0)
    scheduler = AcquisitionScheduler(
        profile=_profile([freq], field_policies={freq: policy}),
        clock=clock,
    )

    first = scheduler.due_requests(now=clock.now())[0]
    scheduler.record_acquisition_failure(
        first,
        reason="acquisition_request_timeout",
        now=clock.now(),
        link_healthy=False,
    )
    retry = scheduler.due_requests(now=clock.now())[0]
    scheduler.record_acquisition_result(retry, _changeset(at=clock.now()))
    clock.advance(2.0)
    third = scheduler.due_requests(now=clock.now())[0]
    scheduler.record_acquisition_failure(
        third,
        reason="acquisition_request_timeout",
        now=clock.now(),
        link_healthy=False,
    )
    # Streak was reset by the success: expedited again.
    assert scheduler.due_requests(now=clock.now())[0].paths == (freq,)


def test_semantic_change_resets_adaptive_cadence_to_base_policy() -> None:
    clock = FreshnessClock(start=220.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    policy = AcquisitionPolicy(
        cadence_seconds=2.0,
        freshness_ttl_seconds=10.0,
        adaptive_decay=AdaptiveDecayPolicy(
            enabled=True,
            idle_multiplier=2.0,
            max_cadence_seconds=8.0,
        ),
    )
    scheduler = AcquisitionScheduler(
        profile=_profile([freq], field_policies={freq: policy}),
        clock=clock,
    )
    first = scheduler.due_requests()[0]
    scheduler.record_acquisition_result(first, _changeset(at=clock.now()))
    clock.advance(4.0)

    second = scheduler.due_requests()[0]
    scheduler.record_acquisition_result(
        second,
        _changeset(
            changes=(FieldChange(path=freq, previous=7_074_000, current=14_074_000),),
            at=clock.now(),
        ),
    )

    diagnostics = scheduler.diagnostics()
    assert diagnostics["cadenceByPath"][str(freq)]["currentCadenceSeconds"] == 2.0
    assert diagnostics["cadenceByPath"][str(freq)]["nextDueMonotonic"] == 226.0
    clock.advance(1.9)
    assert scheduler.due_requests() == ()
    clock.advance(0.1)
    assert scheduler.due_requests()[0].paths == (freq,)


def test_grouped_partial_semantic_change_resets_adaptive_cadence_after_all_paths_complete() -> (
    None
):
    policy = AcquisitionPolicy(
        cadence_seconds=2.0,
        freshness_ttl_seconds=10.0,
        adaptive_decay=AdaptiveDecayPolicy(
            enabled=True,
            idle_multiplier=2.0,
            max_cadence_seconds=8.0,
        ),
    )
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    cases = (
        (
            FreshnessClock(start=230.0),
            freq,
            mode,
            FieldChange(path=freq, previous=7_074_000, current=14_074_000),
        ),
        (
            FreshnessClock(start=250.0),
            mode,
            freq,
            FieldChange(path=mode, previous="USB", current="LSB"),
        ),
    )

    for clock, changed_path, unchanged_path, change in cases:
        scheduler = AcquisitionScheduler(
            profile=_profile(
                [changed_path, unchanged_path],
                field_policies={changed_path: policy, unchanged_path: policy},
            ),
            clock=clock,
        )

        first = scheduler.due_requests()[0]
        scheduler.record_acquisition_result(first, _changeset(at=clock.now()))
        clock.advance(4.0)

        grouped = scheduler.due_requests()[0]
        changed_slice = replace(
            grouped,
            paths=(changed_path,),
            capability_ids=(str(changed_path),),
        )
        scheduler.record_acquisition_result(
            changed_slice,
            _changeset(changes=(change,), at=clock.now()),
        )
        unchanged_slice = scheduler.pending_requests()[0]
        assert unchanged_slice.paths == (unchanged_path,)

        scheduler.record_acquisition_result(
            unchanged_slice,
            _changeset(at=clock.now()),
        )

        diagnostics = scheduler.diagnostics()
        assert (
            diagnostics["cadenceByPath"][str(changed_path)]["currentCadenceSeconds"]
            == 2.0
        )
        assert (
            diagnostics["cadenceByPath"][str(unchanged_path)]["currentCadenceSeconds"]
            == 2.0
        )


@pytest.mark.parametrize("explicit_policy", [False, True])
def test_singleton_success_keeps_unread_group_siblings_due(
    explicit_policy: bool,
) -> None:
    clock = FreshnessClock(start=300.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    policy = AcquisitionPolicy(cadence_seconds=1.0, freshness_ttl_seconds=5.0)
    scheduler = AcquisitionScheduler(
        profile=_profile(
            [freq, mode],
            field_policies={freq: policy, mode: policy} if explicit_policy else {},
        ),
        clock=clock,
    )

    singleton = scheduler.ensure_fresh(
        freq, max_age=0.2, priority="user", reason="client-read"
    )
    assert singleton.request is not None
    clock.advance(0.1)
    scheduler.record_acquisition_result(singleton.request, _changeset(at=clock.now()))

    assert scheduler.pending_requests() == ()
    grouped = scheduler.due_requests()
    assert len(grouped) == 1
    assert set(grouped[0].paths) == {freq, mode}


def test_on_demand_group_with_partial_replies_rearms_its_full_cadence() -> None:
    clock = FreshnessClock(start=320.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    policy = AcquisitionPolicy(cadence_seconds=1.0, freshness_ttl_seconds=5.0)
    scheduler = AcquisitionScheduler(
        profile=_profile([freq, mode], field_policies={freq: policy, mode: policy}),
        clock=clock,
    )
    grouped = scheduler.ensure_fresh(
        (freq, mode), max_age=0.2, priority="user", reason="client-read"
    )
    assert grouped.request is not None
    clock.advance(0.1)
    scheduler.record_acquisition_result(
        replace(grouped.request, paths=(mode,), capability_ids=(str(mode),)),
        _changeset(at=clock.now()),
    )
    pending = scheduler.pending_requests()[0]
    assert pending.paths == (freq,)
    coalesced = scheduler.ensure_fresh(
        freq, max_age=0.2, priority="user", reason="another-client-read"
    )
    assert coalesced.request is not None
    assert coalesced.request.id == grouped.request.id
    clock.advance(0.1)
    scheduler.record_acquisition_result(coalesced.request, _changeset(at=clock.now()))

    assert scheduler.pending_requests() == ()
    clock.advance(0.9)
    assert scheduler.due_requests() == ()
    clock.advance(0.11)
    assert set(scheduler.due_requests()[0].paths) == {freq, mode}


def test_failed_sibling_is_not_credited_by_the_last_successful_reply() -> None:
    clock = FreshnessClock(start=340.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    policy = AcquisitionPolicy(cadence_seconds=1.0, freshness_ttl_seconds=5.0)
    scheduler = AcquisitionScheduler(
        profile=_profile([freq, mode], field_policies={freq: policy, mode: policy}),
        clock=clock,
    )
    grouped = scheduler.due_requests()[0]
    clock.advance(0.1)
    scheduler.record_acquisition_failure(
        grouped,
        failed_paths=(mode,),
        reason="acquisition_request_timeout",
        now=clock.now(),
        link_healthy=False,
    )
    remaining = scheduler.pending_requests()[0]
    assert remaining.paths == (freq,)
    clock.advance(0.1)
    scheduler.record_acquisition_result(remaining, _changeset(at=clock.now()))

    # Keep the first timeout's expedited retry instead of postponing the
    # missing mode by counting the frequency answer as a full-group success.
    assert set(scheduler.due_requests()[0].paths) == {freq, mode}


def test_diagnostics_include_cadence_next_due_pending_pressure_and_counts() -> None:
    clock = FreshnessClock(start=230.0)
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    meter = FieldPath.receiver("main", "meters", "s_meter")
    profile = _profile(
        [freq, meter],
        field_policies={
            # freq_hz declares the default-tier policy explicitly: as an
            # unowned pollable path it would resolve to its live class
            # policy (MOR-2574 step 2) and the 5.0 s base below moves.
            freq: AcquisitionPolicy(),
            meter: AcquisitionPolicy(
                external_cat_pause=ExternalCatPauseBehavior.CONTINUE,
            ),
        },
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=clock)

    scheduler.due_requests()
    scheduler.pause_external_cat(owner="external")
    scheduler.ensure_fresh(
        freq,
        max_age=1.0,
        priority="user",
        reason="deferred-user-read",
    )

    diagnostics = scheduler.diagnostics()

    assert diagnostics["queuedRequestCount"] == 1
    assert diagnostics["deferredRequestCount"] == 1
    assert diagnostics["cadenceByPath"][str(freq)]["baseCadenceSeconds"] == 5.0
    assert diagnostics["cadenceByPath"][str(freq)]["nextDueMonotonic"] == 230.0
    assert diagnostics["requestPressureByPriorityFamily"]["background:meters"] == 1
    assert diagnostics["requestPressureByPriorityFamily"]["user:freq_mode"] == 1


def test_meter_coalescing_latest_sample_wins_and_exposes_drop_counts() -> None:
    clock = FreshnessClock(start=240.0)
    store = StateStore(freshness_clock=clock)
    meter = FieldPath.receiver("main", "meters", "s_meter")
    policy = MeterCoalescingPolicy(window_seconds=0.2, max_samples=2)
    coalescer = MeterObservationCoalescer()

    coalescer.record(_observation(meter, 40, at=clock.now()), policy)
    clock.advance(0.05)
    coalescer.record(_observation(meter, 41, at=clock.now()), policy)
    clock.advance(0.05)
    coalescer.record(_observation(meter, 42, at=clock.now()), policy)

    assert coalescer.flush_due(store, now=clock.now() + 0.14) is None
    changeset = coalescer.flush_due(store, now=clock.now() + 0.2)

    assert changeset is not None
    assert changeset.coalesced is True
    assert changeset.changes[0].current == 42
    assert store.snapshot().field(meter).value == 42
    assert store.snapshot().state_revision == 1
    diagnostics = coalescer.diagnostics()
    assert diagnostics["droppedSampleCount"] == 1
    assert diagnostics["coalescedSampleCount"] == 1
    assert diagnostics["pendingSampleCount"] == 0


def test_meter_coalescing_flush_uses_latest_batch_timestamp_not_last_path() -> None:
    clock = FreshnessClock(start=250.0)
    store = StateStore(freshness_clock=clock)
    power = FieldPath.receiver("main", "meters", "power")
    s_meter = FieldPath.receiver("main", "meters", "s_meter")
    policy = MeterCoalescingPolicy(window_seconds=0.1)
    coalescer = MeterObservationCoalescer()

    coalescer.record(_observation(s_meter, 3, at=10.0), policy)
    coalescer.record(_observation(power, 40, at=10.5), policy)

    changeset = coalescer.flush(store)

    assert changeset is not None
    assert changeset.coalesced is True
    assert changeset.timestamp_monotonic == 10.5
    assert changeset.revision == 2
    assert changeset.observation_seq == 2
    assert {change.path for change in changeset.changes} == {power, s_meter}


def test_meter_coalescing_flush_due_leaves_longer_window_samples_pending() -> None:
    clock = FreshnessClock(start=260.0)
    store = StateStore(freshness_clock=clock)
    power = FieldPath.receiver("main", "meters", "power")
    s_meter = FieldPath.receiver("main", "meters", "s_meter")
    short_policy = MeterCoalescingPolicy(window_seconds=0.1)
    long_policy = MeterCoalescingPolicy(window_seconds=1.0)
    coalescer = MeterObservationCoalescer()

    coalescer.record(_observation(power, 40, at=clock.now()), short_policy)
    coalescer.record(_observation(s_meter, 3, at=clock.now()), long_policy)

    first = coalescer.flush_due(store, now=clock.now() + 0.1)

    assert first is not None
    assert [change.path for change in first.changes] == [power]
    assert store.snapshot().field(power).value == 40
    diagnostics = coalescer.diagnostics()
    assert diagnostics["pendingSampleCount"] == 1
    assert diagnostics["pendingPaths"] == [str(s_meter)]

    second = coalescer.flush_due(store, now=clock.now() + 1.0)

    assert second is not None
    assert [change.path for change in second.changes] == [s_meter]
    assert store.snapshot().field(s_meter).value == 3
    assert coalescer.diagnostics()["pendingSampleCount"] == 0


def test_meter_coalescing_flush_due_defers_same_path_until_latest_window() -> None:
    clock = FreshnessClock(start=270.0)
    store = StateStore(freshness_clock=clock)
    meter = FieldPath.receiver("main", "meters", "s_meter")
    policy = MeterCoalescingPolicy(window_seconds=0.2)
    coalescer = MeterObservationCoalescer()

    coalescer.record(_observation(meter, 40, at=clock.now()), policy)
    clock.advance(0.05)
    coalescer.record(_observation(meter, 41, at=clock.now()), policy)

    assert coalescer.flush_due(store, now=270.2) is None
    diagnostics = coalescer.diagnostics()
    assert diagnostics["coalescedSampleCount"] == 0
    assert diagnostics["pendingSampleCount"] == 2
    assert diagnostics["pendingPaths"] == [str(meter), str(meter)]
    assert diagnostics["nextFlushMonotonic"] == 270.25

    changeset = coalescer.flush_due(store, now=270.25)

    assert changeset is not None
    assert changeset.coalesced is True
    assert changeset.changes[0].current == 41
    assert store.snapshot().field(meter).value == 41
    assert store.snapshot().state_revision == 1
    diagnostics = coalescer.diagnostics()
    assert diagnostics["coalescedSampleCount"] == 1
    assert diagnostics["pendingSampleCount"] == 0


def test_ic7610_real_profile_rf_dsp_toggle_query_for_path() -> None:
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    # cmd16 receiver toggles (operator_toggles family) — MAIN (receiver 0).
    digisel = FieldPath.receiver("main", "operator_toggles", "digisel")
    ipplus = FieldPath.receiver("main", "operator_toggles", "ipplus")
    nb = FieldPath.receiver("main", "operator_toggles", "nb")
    nr = FieldPath.receiver("main", "operator_toggles", "nr")
    auto_notch = FieldPath.receiver("main", "operator_toggles", "auto_notch")
    manual_notch = FieldPath.receiver("main", "operator_toggles", "manual_notch")
    twin_peak_filter = FieldPath.receiver(
        "main", "operator_toggles", "twin_peak_filter"
    )
    # cmd16 receiver operator_controls values — MAIN (receiver 0).
    agc = FieldPath.receiver("main", "operator_controls", "agc")
    audio_peak_filter = FieldPath.receiver(
        "main", "operator_controls", "audio_peak_filter"
    )

    assert executor.query_for_path(digisel) == acquisition_query(
        0x16, sub=0x4E, receiver=0
    )
    assert executor.query_for_path(ipplus) == acquisition_query(
        0x16, sub=0x65, receiver=0
    )
    assert executor.query_for_path(nb) == acquisition_query(0x16, sub=0x22, receiver=0)
    assert executor.query_for_path(nr) == acquisition_query(0x16, sub=0x40, receiver=0)
    assert executor.query_for_path(auto_notch) == acquisition_query(
        0x16, sub=0x41, receiver=0
    )
    assert executor.query_for_path(manual_notch) == acquisition_query(
        0x16, sub=0x48, receiver=0
    )
    assert executor.query_for_path(twin_peak_filter) == acquisition_query(
        0x16, sub=0x4F, receiver=0
    )
    assert executor.query_for_path(agc) == acquisition_query(0x16, sub=0x12, receiver=0)
    assert executor.query_for_path(audio_peak_filter) == acquisition_query(
        0x16, sub=0x32, receiver=0
    )

    # SUB receiver targeting (receiver 1).
    digisel_sub = FieldPath.receiver("sub", "operator_toggles", "digisel")
    assert executor.query_for_path(digisel_sub) == acquisition_query(
        0x16, sub=0x4E, receiver=1
    )

    # Regression guard: the pre-existing operator_controls mappings still hold.
    att = FieldPath.receiver("main", "operator_controls", "att")
    preamp = FieldPath.receiver("main", "operator_controls", "preamp")
    squelch = FieldPath.receiver("main", "operator_controls", "squelch")
    assert executor.query_for_path(att) == acquisition_query(0x11, receiver=0)
    assert executor.query_for_path(preamp) == acquisition_query(
        0x16, sub=0x02, receiver=0
    )
    assert executor.query_for_path(squelch) == acquisition_query(
        0x14, sub=0x03, receiver=0
    )


def test_ic7610_real_profile_rf_dsp_toggles_pollable_and_emit_reads() -> None:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None

    target_paths: tuple[FieldPath, ...] = tuple(
        FieldPath.receiver(receiver, "operator_toggles", name)
        for receiver in ("main", "sub")
        for name in (
            "digisel",
            "ipplus",
            "nb",
            "nr",
            "auto_notch",
            "manual_notch",
            "twin_peak_filter",
        )
    ) + tuple(
        FieldPath.receiver(receiver, "operator_controls", name)
        for receiver in ("main", "sub")
        for name in ("agc", "audio_peak_filter")
    )

    for path in target_paths:
        assert acquisition.capability_for(path).can_poll is True
        policy = acquisition.policy_for(path)
        assert policy == acquisition_policy_for_class(acquisition_class_for_path(path))

    clock = FreshnessClock(start=300.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert set(target_paths) <= due_paths

    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    for request in requests:
        if not any(path in target_paths for path in request.paths):
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    expected = {
        acquisition_query(0x16, sub=0x4E, receiver=0),
        acquisition_query(0x16, sub=0x65, receiver=0),
        acquisition_query(0x16, sub=0x22, receiver=0),
        acquisition_query(0x16, sub=0x40, receiver=0),
        acquisition_query(0x16, sub=0x41, receiver=0),
        acquisition_query(0x16, sub=0x48, receiver=0),
        acquisition_query(0x16, sub=0x4F, receiver=0),
        acquisition_query(0x16, sub=0x12, receiver=0),
        acquisition_query(0x16, sub=0x32, receiver=0),
        acquisition_query(0x16, sub=0x4E, receiver=1),
        acquisition_query(0x16, sub=0x65, receiver=1),
        acquisition_query(0x16, sub=0x22, receiver=1),
        acquisition_query(0x16, sub=0x40, receiver=1),
        acquisition_query(0x16, sub=0x41, receiver=1),
        acquisition_query(0x16, sub=0x48, receiver=1),
        acquisition_query(0x16, sub=0x4F, receiver=1),
        acquisition_query(0x16, sub=0x12, receiver=1),
        acquisition_query(0x16, sub=0x32, receiver=1),
    }
    assert expected <= set(sent)


def test_ic7610_real_profile_level_query_for_path() -> None:
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    # Receiver levels (cmd 0x14, operator_controls family) — MAIN (receiver 0).
    nr_level = FieldPath.receiver("main", "operator_controls", "nr_level")
    nb_level = FieldPath.receiver("main", "operator_controls", "nb_level")
    pbt_inner = FieldPath.receiver("main", "operator_controls", "pbt_inner")
    pbt_outer = FieldPath.receiver("main", "operator_controls", "pbt_outer")
    apf_type_level = FieldPath.receiver("main", "operator_controls", "apf_type_level")

    assert executor.query_for_path(nr_level) == acquisition_query(
        0x14, sub=0x06, receiver=0
    )
    assert executor.query_for_path(nb_level) == acquisition_query(
        0x14, sub=0x12, receiver=0
    )
    assert executor.query_for_path(pbt_inner) == acquisition_query(
        0x14, sub=0x07, receiver=0
    )
    assert executor.query_for_path(pbt_outer) == acquisition_query(
        0x14, sub=0x08, receiver=0
    )
    assert executor.query_for_path(apf_type_level) == acquisition_query(
        0x14, sub=0x05, receiver=0
    )

    # SUB receiver targeting (receiver 1).
    nr_level_sub = FieldPath.receiver("sub", "operator_controls", "nr_level")
    assert executor.query_for_path(nr_level_sub) == acquisition_query(
        0x14, sub=0x06, receiver=1
    )

    # Global levels (cmd 0x14, single global path) — receiver is None.
    power_level = FieldPath.global_("operator_controls", "power_level")
    mic_gain = FieldPath.global_("operator_controls", "mic_gain")
    compressor_level = FieldPath.global_("operator_controls", "compressor_level")
    monitor_gain = FieldPath.global_("operator_controls", "monitor_gain")
    vox_gain = FieldPath.global_("operator_controls", "vox_gain")
    anti_vox_gain = FieldPath.global_("operator_controls", "anti_vox_gain")
    cw_pitch = FieldPath.global_("operator_controls", "cw_pitch")
    key_speed = FieldPath.global_("operator_controls", "key_speed")

    assert executor.query_for_path(power_level) == acquisition_query(0x14, sub=0x0A)
    assert executor.query_for_path(mic_gain) == acquisition_query(0x14, sub=0x0B)
    assert executor.query_for_path(compressor_level) == acquisition_query(
        0x14, sub=0x0E
    )
    assert executor.query_for_path(monitor_gain) == acquisition_query(0x14, sub=0x15)
    assert executor.query_for_path(vox_gain) == acquisition_query(0x14, sub=0x16)
    assert executor.query_for_path(anti_vox_gain) == acquisition_query(0x14, sub=0x17)
    assert executor.query_for_path(cw_pitch) == acquisition_query(0x14, sub=0x09)
    assert executor.query_for_path(key_speed) == acquisition_query(0x14, sub=0x0C)

    # Regression guard: Batch-1 toggles and att/preamp/squelch still map.
    digisel = FieldPath.receiver("main", "operator_toggles", "digisel")
    att = FieldPath.receiver("main", "operator_controls", "att")
    preamp = FieldPath.receiver("main", "operator_controls", "preamp")
    squelch = FieldPath.receiver("main", "operator_controls", "squelch")
    assert executor.query_for_path(digisel) == acquisition_query(
        0x16, sub=0x4E, receiver=0
    )
    assert executor.query_for_path(att) == acquisition_query(0x11, receiver=0)
    assert executor.query_for_path(preamp) == acquisition_query(
        0x16, sub=0x02, receiver=0
    )
    assert executor.query_for_path(squelch) == acquisition_query(
        0x14, sub=0x03, receiver=0
    )


def test_ic7610_real_profile_levels_pollable_and_emit_reads() -> None:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None

    receiver_paths: tuple[FieldPath, ...] = tuple(
        FieldPath.receiver(receiver, "operator_controls", name)
        for receiver in ("main", "sub")
        for name in (
            "nr_level",
            "nb_level",
            "pbt_inner",
            "pbt_outer",
            "apf_type_level",
        )
    )
    global_paths: tuple[FieldPath, ...] = tuple(
        FieldPath.global_("operator_controls", name)
        for name in (
            "power_level",
            "mic_gain",
            "compressor_level",
            "monitor_gain",
            "vox_gain",
            "anti_vox_gain",
            "cw_pitch",
            "key_speed",
        )
    )
    target_paths = receiver_paths + global_paths

    for path in target_paths:
        assert acquisition.capability_for(path).can_poll is True
        policy = acquisition.policy_for(path)
        assert policy == acquisition_policy_for_class(acquisition_class_for_path(path))

    clock = FreshnessClock(start=300.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert set(target_paths) <= due_paths

    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    for request in requests:
        if not any(path in target_paths for path in request.paths):
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    expected = {
        # Receiver levels — main (0) + sub (1).
        acquisition_query(0x14, sub=0x06, receiver=0),
        acquisition_query(0x14, sub=0x12, receiver=0),
        acquisition_query(0x14, sub=0x07, receiver=0),
        acquisition_query(0x14, sub=0x08, receiver=0),
        acquisition_query(0x14, sub=0x05, receiver=0),
        acquisition_query(0x14, sub=0x06, receiver=1),
        acquisition_query(0x14, sub=0x12, receiver=1),
        acquisition_query(0x14, sub=0x07, receiver=1),
        acquisition_query(0x14, sub=0x08, receiver=1),
        acquisition_query(0x14, sub=0x05, receiver=1),
        # Global levels — once.
        acquisition_query(0x14, sub=0x0A),
        acquisition_query(0x14, sub=0x0B),
        acquisition_query(0x14, sub=0x0E),
        acquisition_query(0x14, sub=0x15),
        acquisition_query(0x14, sub=0x16),
        acquisition_query(0x14, sub=0x17),
        acquisition_query(0x14, sub=0x09),
        acquisition_query(0x14, sub=0x0C),
    }
    assert expected <= set(sent)


def test_ic7610_real_profile_filter_width_query_for_path() -> None:
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    filter_width_main = FieldPath.active("main", "freq_mode", "filter_width")
    filter_width_sub = FieldPath.active("sub", "freq_mode", "filter_width")
    assert executor.query_for_path(filter_width_main) == acquisition_query(
        0x1A, sub=0x03, receiver=0
    )
    assert executor.query_for_path(filter_width_sub) == acquisition_query(
        0x1A, sub=0x03, receiver=1
    )

    # Regression guard: sibling freq_mode mappings stay byte-identical.
    freq_hz = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    assert executor.query_for_path(freq_hz) == acquisition_query(0x25, selector=0)
    assert executor.query_for_path(mode) == acquisition_query(0x26, selector=0)


def test_filter_num_and_data_mode_query_for_path() -> None:
    """MOR-1546: filter-select (filter_num) piggybacks on the SAME 0x26
    selected/unselected mode readback ``mode`` already uses -- the filter
    byte in that response (``parse_selected_mode_response`` /
    ``_civ_rx.py``'s cmd 0x26 observation branch already emits a
    ``filter_num`` observation alongside ``mode``/``data_mode`` from that one
    response, this only teaches the executor how to REQUEST it). data_mode
    has its own dedicated read (CI-V 0x1A 0x06, ``get_data_mode`` in every
    profile's ``[commands]`` table), matching ``filter_width``'s
    selected-only (no "unselected") shape rather than ``mode``'s.
    """
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    filter_num_main = FieldPath.active("main", "freq_mode", "filter_num")
    filter_num_sub = FieldPath.active("sub", "freq_mode", "filter_num")
    assert executor.query_for_path(filter_num_main) == acquisition_query(
        0x26, selector=0
    )
    assert executor.query_for_path(filter_num_sub) == acquisition_query(
        0x26, selector=1
    )

    data_mode_main = FieldPath.active("main", "freq_mode", "data_mode")
    data_mode_sub = FieldPath.active("sub", "freq_mode", "data_mode")
    assert executor.query_for_path(data_mode_main) == acquisition_query(
        0x1A, sub=0x06, receiver=0
    )
    assert executor.query_for_path(data_mode_sub) == acquisition_query(
        0x1A, sub=0x06, receiver=1
    )

    # filter_num follows mode's selector scheme for the unselected slot
    # (0x26 answers for either VFO); data_mode has no VFO-selector read at
    # all, same as filter_width.
    filter_num_unselected = FieldPath.unselected("main", "freq_mode", "filter_num")
    data_mode_unselected = FieldPath.unselected("main", "freq_mode", "data_mode")
    assert executor.query_for_path(filter_num_unselected) == acquisition_query(
        0x26, selector=1
    )
    assert executor.query_for_path(data_mode_unselected) is None


def test_ic7300_real_profile_filter_num_and_data_mode_have_capability() -> None:
    """MOR-1546: without a declared acquisition capability, ``ensure_fresh``
    rejects the path as UNAVAILABLE before it ever reaches the executor
    (``AcquisitionScheduler._availability_for``) -- so the post-write
    readback alone is not sufficient, the profile must also
    declare these two fields. Both are command_response_observable-only
    (event-driven), not ``polling_only``.

    A command_response_observable field with no ``field_policies`` entry is
    never primed by ``AcquisitionScheduler.prime_unobserved`` (it only
    iterates ``field_policies``). Both fields carry the on-demand
    ``field_policies`` shape ``vox_on`` carries -- not ``polling_only``, so
    ``due_requests`` still never touches them.
    """
    profile = get_radio_profile("IC-7300")
    acquisition = profile.state_acquisition
    assert acquisition is not None

    filter_num = FieldPath.active("main", "freq_mode", "filter_num")
    data_mode = FieldPath.active("main", "freq_mode", "data_mode")
    on_demand = FieldPath.global_("tx_state", "vox_on")

    filter_cap = acquisition.capability_for(filter_num)
    data_mode_cap = acquisition.capability_for(data_mode)
    assert filter_cap.command_response_observable is True
    assert filter_cap.polling is False
    assert data_mode_cap.command_response_observable is True
    assert data_mode_cap.polling is False

    # Event-driven only, primable, same field_policies shape as vox_on.
    on_demand_policy = acquisition.policy_for(on_demand)
    for path in (filter_num, data_mode):
        assert path in acquisition.field_policies
        policy = acquisition.policy_for(path)
        assert policy.cadence_seconds == on_demand_policy.cadence_seconds
        assert policy.freshness_ttl_seconds == on_demand_policy.freshness_ttl_seconds
        assert (
            policy.reconciliation_priority == on_demand_policy.reconciliation_priority
        )
        assert policy.adaptive_decay.enabled is False


def test_ic7300_real_profile_ipplus_is_polled_as_plain_cmd16_read() -> None:
    """MOR-2449: IP+ uses the single-RX 0x16/0x65 query, never cmd29."""
    profile = get_radio_profile("IC-7300")
    acquisition = profile.state_acquisition
    assert acquisition is not None
    ipplus = FieldPath.receiver("main", "operator_toggles", "ipplus")

    capability = acquisition.capability_for(ipplus)
    assert capability.can_poll is True
    assert ipplus in acquisition.pollable_paths()
    policy = acquisition.policy_for(ipplus)
    assert policy == acquisition_policy_for_class(acquisition_class_for_path(ipplus))

    scheduler = AcquisitionScheduler(
        profile=acquisition, clock=FreshnessClock(start=300.0)
    )
    request = next(
        request for request in scheduler.due_requests() if ipplus in request.paths
    )

    executor, sent = recording_executor(profile, supports_cmd29=profile.supports_cmd29)
    execution = asyncio.run(executor.execute(request, already_sent_paths=frozenset()))

    assert execution.failed_paths == ()
    assert executor.query_for_path(ipplus) == acquisition_query(
        0x16, sub=0x65, receiver=0
    )
    assert acquisition_query(0x16, sub=0x65) in sent
    assert profile.cmd29_routes == frozenset()


def test_ic7610_real_profile_filter_width_pollable_and_emit_reads() -> None:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None

    target_paths: tuple[FieldPath, ...] = (
        FieldPath.active("main", "freq_mode", "filter_width"),
        FieldPath.active("sub", "freq_mode", "filter_width"),
    )

    for path in target_paths:
        assert acquisition.capability_for(path).can_poll is True
        policy = acquisition.policy_for(path)
        assert policy == acquisition_policy_for_class(acquisition_class_for_path(path))

    clock = FreshnessClock(start=300.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert set(target_paths) <= due_paths

    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    for request in requests:
        if not any(path in target_paths for path in request.paths):
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    assert {
        acquisition_query(0x1A, sub=0x03, receiver=0),
        acquisition_query(0x1A, sub=0x03, receiver=1),
    } <= set(sent)


def test_ic7610_real_profile_tx_vox_toggle_query_for_path() -> None:
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    # GLOBAL cmd16 tx_state toggles — receiver is None (global path).
    compressor_on = FieldPath.global_("tx_state", "compressor_on")
    monitor_on = FieldPath.global_("tx_state", "monitor_on")
    vox_on = FieldPath.global_("tx_state", "vox_on")
    # RECEIVER cmd1A/04 operator_controls value — MAIN/SUB.
    agc_tc_main = FieldPath.receiver("main", "operator_controls", "agc_time_constant")
    agc_tc_sub = FieldPath.receiver("sub", "operator_controls", "agc_time_constant")

    assert executor.query_for_path(compressor_on) == acquisition_query(0x16, sub=0x44)
    assert executor.query_for_path(monitor_on) == acquisition_query(0x16, sub=0x45)
    assert executor.query_for_path(vox_on) == acquisition_query(0x16, sub=0x46)
    assert executor.query_for_path(agc_tc_main) == acquisition_query(
        0x1A, sub=0x04, receiver=0
    )
    assert executor.query_for_path(agc_tc_sub) == acquisition_query(
        0x1A, sub=0x04, receiver=1
    )

    # Regression guard: pre-existing global tx_state mappings still hold.
    ptt = FieldPath.global_("tx_state", "ptt")
    rit_on = FieldPath.global_("tx_state", "rit_on")
    rit_tx = FieldPath.global_("tx_state", "rit_tx")
    assert executor.query_for_path(ptt) == acquisition_query(0x1C, sub=0x00)
    assert executor.query_for_path(rit_on) == acquisition_query(0x21, sub=0x01)
    assert executor.query_for_path(rit_tx) == acquisition_query(0x21, sub=0x02)

    # Regression guard: pre-existing operator_controls mappings still hold.
    att = FieldPath.receiver("main", "operator_controls", "att")
    preamp = FieldPath.receiver("main", "operator_controls", "preamp")
    agc = FieldPath.receiver("main", "operator_controls", "agc")
    squelch = FieldPath.receiver("main", "operator_controls", "squelch")
    assert executor.query_for_path(att) == acquisition_query(0x11, receiver=0)
    assert executor.query_for_path(preamp) == acquisition_query(
        0x16, sub=0x02, receiver=0
    )
    assert executor.query_for_path(agc) == acquisition_query(0x16, sub=0x12, receiver=0)
    assert executor.query_for_path(squelch) == acquisition_query(
        0x14, sub=0x03, receiver=0
    )


def test_ic7610_real_profile_tx_vox_pollable_and_emit_reads() -> None:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None

    global_toggles: tuple[FieldPath, ...] = (
        FieldPath.global_("tx_state", "compressor_on"),
        FieldPath.global_("tx_state", "monitor_on"),
        FieldPath.global_("tx_state", "vox_on"),
    )
    agc_tc_paths: tuple[FieldPath, ...] = tuple(
        FieldPath.receiver(receiver, "operator_controls", "agc_time_constant")
        for receiver in ("main", "sub")
    )
    target_paths = global_toggles + agc_tc_paths

    for path in target_paths:
        assert acquisition.capability_for(path).can_poll is True
        policy = acquisition.policy_for(path)
        assert policy == acquisition_policy_for_class(acquisition_class_for_path(path))

    clock = FreshnessClock(start=300.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert set(target_paths) <= due_paths

    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    for request in requests:
        if not any(path in target_paths for path in request.paths):
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    expected = {
        acquisition_query(0x16, sub=0x44),
        acquisition_query(0x16, sub=0x45),
        acquisition_query(0x16, sub=0x46),
        acquisition_query(0x1A, sub=0x04, receiver=0),
        acquisition_query(0x1A, sub=0x04, receiver=1),
    }
    assert expected <= set(sent)


def test_ic7300_vox_delay_query_for_path_ctl_mem_multibyte_sub() -> None:
    """MOR-1483 (leg 2): voxDelay's CI-V read is a 2-byte ctl-mem sub-address

    (``1A 05 01 91`` — see ``rigs/ic7300.toml``'s ``get_vox_delay``), which the
    query must preserve as semantic frame parts. ``query_for_path`` returns
    sub-command 0x05 with the two-byte ctl-mem control number as frame data.
    """

    vox_delay = FieldPath.global_("operator_controls", "vox_delay")
    executor, _sent = recording_executor(get_radio_profile("IC-7300"))

    query = executor.query_for_path(vox_delay)

    assert query == acquisition_query(0x1A, sub=0x05, data=b"\x01\x91")


def test_ic7300_real_profile_vox_delay_is_primed_and_executor_builds_multibyte_frame() -> (
    None
):
    """MOR-1483 (leg 2) end-to-end: never-observed voxDelay, policy present.

    ``prime_unobserved`` queues a BACKGROUND read for the never-observed
    ``global.operator_controls.vox_delay`` field (membership added to
    ``rigs/ic7300.toml``'s non-polling ``field_policies``/
    ``command_response_observable`` alongside voxOn/monitorOn), and the CI-V
    executor must build the correct multi-byte ``1A 05 01 91`` frame for it —
    the exact wire bytes ``rigs/ic7300.toml``'s ``get_vox_delay`` declares.
    """

    acquisition = load_rig(RIGS_DIR / "ic7300.toml").to_profile().state_acquisition
    assert acquisition is not None

    vox_delay = FieldPath.global_("operator_controls", "vox_delay")
    assert acquisition.capability_for(vox_delay).can_poll is False
    assert acquisition.capability_for(vox_delay).command_response_observable is True

    clock = FreshnessClock(start=400.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)

    queued = scheduler.prime_unobserved(observed_paths=())
    request = next(req for req in queued if vox_delay in req.paths)
    assert request.acquisition_method == "command_response"

    executor, sent = recording_executor(get_radio_profile("IC-7300"))
    execution = asyncio.run(executor.execute(request, already_sent_paths=frozenset()))
    assert execution.failed_paths == ()
    assert acquisition_query(0x1A, sub=0x05, data=b"\x01\x91") in sent


def test_ic7300_real_profile_primes_tone_and_tsql_freq_and_sends_1b_reads() -> None:
    """MOR-2234 group B: the scheduler must actually ask for tone/TSQL freq.

    ``rigs/ic7300.toml`` declares ``get_tone_freq``/``get_tsql_freq`` and
    ``runtime/_civ_rx.py`` decodes the ``0x1B`` replies, but neither path
    appeared in any ``[state_acquisition.capabilities]`` list, so
    ``capability_for`` returned the default UNKNOWN and no acquisition
    mechanism ever reached them. Driving the real scheduler over a full
    round-robin sweep of ``field_policies`` must queue both paths and the
    CI-V executor must emit their declared ``1B 00`` / ``1B 01`` reads.
    """

    acquisition = load_rig(RIGS_DIR / "ic7300.toml").to_profile().state_acquisition
    assert acquisition is not None

    tone_freq = FieldPath.receiver("main", "operator_controls", "tone_freq")
    tsql_freq = FieldPath.receiver("main", "operator_controls", "tsql_freq")
    for path in (tone_freq, tsql_freq):
        capability = acquisition.capability_for(path)
        assert capability.is_unavailable is False
        assert capability.can_poll is False
        assert capability.command_response_observable is True

    clock = FreshnessClock(start=400.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)

    # prime_unobserved caps each call at a burst limit and advances a
    # round-robin cursor, so one call need not reach every policy field.
    # len(field_policies) calls bound a full sweep from any start offset.
    # A path already queued under a pending key is re-emitted (as a new
    # frozen AcquisitionRequest, same id, more paths) each time another path
    # joins that key's coalesced group -- record the LATEST object per path,
    # not the first, so the coalescing check below compares the converged
    # group rather than a stale mid-sweep snapshot (MOR-2425: adding two more
    # non-polling fields elsewhere shifted how many calls this group takes to
    # converge).
    request_by_path: dict[FieldPath, Any] = {}
    for _ in range(len(acquisition.field_policies)):
        for request in scheduler.prime_unobserved(observed_paths=()):
            for path in request.paths:
                request_by_path[path] = request
    assert {tone_freq, tsql_freq} <= set(request_by_path)

    # Both paths coalesce into one request (same scope/family/receiver/
    # method/policy key), so one execution covers them.
    request = request_by_path[tone_freq]
    assert request_by_path[tsql_freq] is request
    assert request.acquisition_method == "command_response"

    executor, sent = recording_executor(get_radio_profile("IC-7300"))
    execution = asyncio.run(executor.execute(request, already_sent_paths=frozenset()))
    assert execution.failed_paths == ()
    assert acquisition_query(0x1B, sub=0x00, receiver=0) in sent
    assert acquisition_query(0x1B, sub=0x01, receiver=0) in sent


def test_ic7610_real_profile_vfo_global_query_for_path() -> None:
    executor, sent = recording_executor(get_radio_profile("IC-7610"))

    # GLOBAL tx_state split — cmd 0x0F, no sub (no-data read), receiver None.
    split = FieldPath.global_("tx_state", "split")
    # GLOBAL tx_state dual_watch — cmd 0x07 with C2 data, no receiver route.
    dual_watch = FieldPath.global_("tx_state", "dual_watch")
    # MOR-488 batch 6: tuning_step polling removed (the web does its own
    # frequency-stepping and never reads the radio's tuning-step), so the
    # slow_state branch no longer maps it — query_for_path returns None.
    tuning_step = FieldPath.global_("slow_state", "tuning_step")

    assert executor.query_for_path(split) == acquisition_query(0x0F)
    assert executor.query_for_path(dual_watch) == acquisition_query(0x07, data=b"\xc2")
    assert executor.query_for_path(tuning_step) is None

    # Regression guard: pre-existing global tx_state mappings still hold.
    ptt = FieldPath.global_("tx_state", "ptt")
    rit_on = FieldPath.global_("tx_state", "rit_on")
    rit_tx = FieldPath.global_("tx_state", "rit_tx")
    compressor_on = FieldPath.global_("tx_state", "compressor_on")
    monitor_on = FieldPath.global_("tx_state", "monitor_on")
    vox_on = FieldPath.global_("tx_state", "vox_on")
    assert executor.query_for_path(ptt) == acquisition_query(0x1C, sub=0x00)
    assert executor.query_for_path(rit_on) == acquisition_query(0x21, sub=0x01)
    assert executor.query_for_path(rit_tx) == acquisition_query(0x21, sub=0x02)
    assert executor.query_for_path(compressor_on) == acquisition_query(0x16, sub=0x44)
    assert executor.query_for_path(monitor_on) == acquisition_query(0x16, sub=0x45)
    assert executor.query_for_path(vox_on) == acquisition_query(0x16, sub=0x46)

    # Regression guard: pre-existing global slow_state mapping still holds.
    active = FieldPath.global_("slow_state", "active")
    assert executor.query_for_path(active) == acquisition_query(0x07, data=b"\xd2")


def test_ic7610_real_profile_vfo_global_pollable_and_emit_reads() -> None:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None

    fast_paths: tuple[FieldPath, ...] = (
        FieldPath.global_("tx_state", "split"),
        FieldPath.global_("tx_state", "dual_watch"),
    )
    target_paths = fast_paths

    for path in fast_paths:
        assert acquisition.capability_for(path).can_poll is True
        policy = acquisition.policy_for(path)
        assert policy == acquisition_policy_for_class(acquisition_class_for_path(path))

    # MOR-488 batch 6: tuning_step is no longer polled — not in polling_only and
    # its slow_state read mapping was removed.
    tuning_step = FieldPath.global_("slow_state", "tuning_step")
    assert acquisition.capability_for(tuning_step).can_poll is False

    clock = FreshnessClock(start=400.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert set(target_paths) <= due_paths
    assert tuning_step not in due_paths

    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    for request in requests:
        if not any(path in target_paths for path in request.paths):
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    expected = {
        acquisition_query(0x0F),
        acquisition_query(0x07, data=b"\xc2"),
    }
    assert expected <= set(sent)
    # MOR-488 batch 6: tuning_step read (0x10) is no longer emitted.
    assert acquisition_query(0x10) not in set(sent)


@pytest.mark.parametrize("model", ["G7250", "X6200", "IC-705"])
def test_tuner_status_is_polled_with_the_read_form_only(model: str) -> None:
    """The read carries no data byte: ``1C 01 02`` would start a tune."""
    profile = get_radio_profile(model)
    executor, _ = recording_executor(profile)
    tuner_status = FieldPath.global_("operator_controls", "tuner_status")

    assert profile.supports_capability("tuner")
    assert profile.supports_command("set_tuner_status")
    assert executor.query_for_path(tuner_status) == acquisition_query(0x1C, sub=0x01)


def test_ic9700_real_profile_tone_tuner_query_for_path() -> None:
    executor, sent = recording_executor(get_radio_profile("IC-9700"))

    # cmd16 receiver toggles (operator_toggles family) — MAIN (receiver 0).
    repeater_tone = FieldPath.receiver("main", "operator_toggles", "repeater_tone")
    repeater_tsql = FieldPath.receiver("main", "operator_toggles", "repeater_tsql")
    # cmd1B receiver tone/TSQL freq (operator_controls family) — MAIN (receiver 0).
    tone_freq = FieldPath.receiver("main", "operator_controls", "tone_freq")
    tsql_freq = FieldPath.receiver("main", "operator_controls", "tsql_freq")
    # GLOBAL operator_controls tuner_status — cmd 0x1C sub 0x01, NO data byte
    # (read form), receiver None. The set form (0x1C 0x01 + 0x00/0x01/0x02) is
    # never used by polling, so a poll cannot turn the tuner on or start a tune.
    tuner_status = FieldPath.global_("operator_controls", "tuner_status")

    # MOR-3623: the IC-9700 declares get_tone_squelch_type, so the shared
    # resolver rides the one 16 5D selector read for both booleans — the
    # same preference the IC-705 profile gets from the same declaration.
    assert executor.query_for_path(repeater_tone) == acquisition_query(
        0x16, sub=0x5D, receiver=0
    )
    assert executor.query_for_path(repeater_tsql) == acquisition_query(
        0x16, sub=0x5D, receiver=0
    )
    assert executor.query_for_path(tone_freq) == acquisition_query(
        0x1B, sub=0x00, receiver=0
    )
    assert executor.query_for_path(tsql_freq) == acquisition_query(
        0x1B, sub=0x01, receiver=0
    )
    assert executor.query_for_path(tuner_status) == acquisition_query(0x1C, sub=0x01)

    # SUB receiver targeting (receiver 1).
    repeater_tone_sub = FieldPath.receiver("sub", "operator_toggles", "repeater_tone")
    repeater_tsql_sub = FieldPath.receiver("sub", "operator_toggles", "repeater_tsql")
    tone_freq_sub = FieldPath.receiver("sub", "operator_controls", "tone_freq")
    tsql_freq_sub = FieldPath.receiver("sub", "operator_controls", "tsql_freq")
    assert executor.query_for_path(repeater_tone_sub) == acquisition_query(
        0x16, sub=0x5D, receiver=1
    )
    assert executor.query_for_path(repeater_tsql_sub) == acquisition_query(
        0x16, sub=0x5D, receiver=1
    )
    assert executor.query_for_path(tone_freq_sub) == acquisition_query(
        0x1B, sub=0x00, receiver=1
    )
    assert executor.query_for_path(tsql_freq_sub) == acquisition_query(
        0x1B, sub=0x01, receiver=1
    )

    # Regression guard: pre-existing receiver toggle/nonlevel mappings hold.
    digisel = FieldPath.receiver("main", "operator_toggles", "digisel")
    att = FieldPath.receiver("main", "operator_controls", "att")
    preamp = FieldPath.receiver("main", "operator_controls", "preamp")
    agc = FieldPath.receiver("main", "operator_controls", "agc")
    agc_time_constant = FieldPath.receiver(
        "main", "operator_controls", "agc_time_constant"
    )
    assert executor.query_for_path(digisel) is None
    assert executor.query_for_path(att) == acquisition_query(0x11, receiver=0)
    assert executor.query_for_path(preamp) == acquisition_query(
        0x16, sub=0x02, receiver=0
    )
    assert executor.query_for_path(agc) == acquisition_query(0x16, sub=0x12, receiver=0)
    assert executor.query_for_path(agc_time_constant) == acquisition_query(
        0x1A, sub=0x04, receiver=0
    )

    # Regression guard: pre-existing global level mapping (0x14) still holds.
    power_level = FieldPath.global_("operator_controls", "power_level")
    assert executor.query_for_path(power_level) == acquisition_query(0x14, sub=0x0A)


def test_ic7610_real_profile_tuner_pollable_tone_absent() -> None:
    """MOR-661: the IC-7610 has no FM-repeater CTCSS tone feature, so its
    tone/tsql state-acquisition paths are removed — they are no longer pollable
    and never scheduled. The unrelated tuner_status path still polls."""
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None

    fast_paths: tuple[FieldPath, ...] = (
        FieldPath.global_("operator_controls", "tuner_status"),
    )
    # Tone/tsql paths were removed from the profile: not pollable anymore.
    removed_tone_paths: tuple[FieldPath, ...] = tuple(
        FieldPath.receiver(receiver, "operator_toggles", name)
        for receiver in ("main", "sub")
        for name in ("repeater_tone", "repeater_tsql")
    ) + tuple(
        FieldPath.receiver(receiver, "operator_controls", name)
        for receiver in ("main", "sub")
        for name in ("tone_freq", "tsql_freq")
    )

    for path in fast_paths:
        assert acquisition.capability_for(path).can_poll is True
        policy = acquisition.policy_for(path)
        assert policy == acquisition_policy_for_class(acquisition_class_for_path(path))

    for path in removed_tone_paths:
        assert acquisition.capability_for(path).can_poll is False

    clock = FreshnessClock(start=500.0)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    requests = scheduler.due_requests()
    due_paths = {path for request in requests for path in request.paths}
    assert set(fast_paths) <= due_paths
    # No removed tone/tsql path is ever scheduled.
    assert not (set(removed_tone_paths) & due_paths)

    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    for request in requests:
        if not any(path in fast_paths for path in request.paths):
            continue
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()

    # tuner_status (0x1C/0x01) is still emitted; no tone/tsql commands ever are.
    assert acquisition_query(0x1C, sub=0x01) in set(sent)
    tone_tsql_cmds = {
        (part.command, part.sub)
        for part in map(civ_frame_parts, sent)
        if (part.command, part.sub)
        in {(0x16, 0x42), (0x16, 0x43), (0x1B, 0x00), (0x1B, 0x01)}
    }
    assert tone_tsql_cmds == set()


@pytest.mark.asyncio
async def test_unsupported_cmd29_route_falls_back_main_and_refuses_sub() -> None:

    executor, sent = recording_executor(
        get_radio_profile("IC-7610"),
        supports_cmd29=lambda _command, _sub: False,
    )
    main_af = FieldPath.receiver("main", "operator_controls", "af_level")
    sub_af = FieldPath.receiver("sub", "operator_controls", "af_level")
    scheduler = AcquisitionScheduler(profile=_profile([main_af, sub_af]))
    requests = scheduler.due_requests()

    results = [
        await executor.execute(request, already_sent_paths=frozenset())
        for request in requests
    ]

    assert sent == [acquisition_query(0x14, sub=0x01)]
    assert {path for result in results for path in result.sent_paths} == {main_af}
    assert {path for result in results for path in result.failed_paths} == {sub_af}
    assert all(
        result.failure_reason in {"", "no_civ_receiver_route"} for result in results
    )


def test_ic7300_relative_vfo_paths_use_selected_unselected_25_26_selectors() -> None:
    executor, _sent = recording_executor(
        get_radio_profile("IC-7300"),
        supports_cmd29=lambda _command, _sub: False,
    )

    assert executor.query_for_path(
        FieldPath.active("main", "freq_mode", "freq_hz")
    ) == acquisition_query(0x25, selector=0)
    assert executor.query_for_path(
        FieldPath.unselected("main", "freq_mode", "freq_hz")
    ) == acquisition_query(0x25, selector=1)
    assert executor.query_for_path(
        FieldPath.active("main", "freq_mode", "mode")
    ) == acquisition_query(0x26, selector=0)
    assert executor.query_for_path(
        FieldPath.unselected("main", "freq_mode", "mode")
    ) == acquisition_query(0x26, selector=1)


@pytest.mark.asyncio
async def test_ic7300_executor_preserves_dedupe_for_plain_profile_route() -> None:
    power = FieldPath.global_("operator_controls", "power_level")
    compressor = FieldPath.global_("tx_state", "compressor_on")
    scheduler = AcquisitionScheduler(profile=_profile([power, compressor]))
    executor, sent = recording_executor(
        get_radio_profile("IC-7300"),
        supports_cmd29=lambda _command, _sub: False,
    )

    for request in scheduler.due_requests():
        result = await executor.execute(
            request,
            already_sent_paths=frozenset({power}),
        )
        assert power not in result.sent_paths

    assert sent == [acquisition_query(0x16, sub=0x44)]


@contextlib.contextmanager
def _recorded_freshness_ticks() -> Iterator[list[float]]:
    """Record a monotonic timestamp for every ``StateFreshnessService.tick``."""

    stamps: list[float] = []
    real_tick = StateFreshnessService.tick

    def _tick(
        service: StateFreshnessService, *, now: float | None = None
    ) -> SnapshotDelta:
        stamps.append(time.monotonic())
        return real_tick(service, now=now)

    with patch.object(StateFreshnessService, "tick", _tick):
        yield stamps


@pytest.mark.asyncio
async def test_second_run_does_not_add_a_second_ticking_loop() -> None:
    """Two concurrent ``run()`` calls on one service tick as one loop.

    Combined mode (``rigplane web --rigctld``) shares a single
    ``StateFreshnessService`` between the two seats and each seat starts its
    own driver task over it (``web/web_startup.py: start_web_server`` and
    ``rigctld/server.py: RigctldServer._start_state_freshness_task``).

    The discriminator is the gap between consecutive ticks, not their count.
    ``asyncio.sleep`` does not return early, so one loop leaves at least
    ``interval_seconds`` between ticks however loaded the host is; two loops
    started back to back share a sleep phase and tick in closely spaced
    pairs, which drives the minimum gap towards zero.
    """

    interval = 0.02
    service = StateFreshnessService(store=StateStore(), interval_seconds=interval)

    with _recorded_freshness_ticks() as stamps:
        first = asyncio.create_task(service.run(), name="web-state-freshness")
        second = asyncio.create_task(service.run(), name="rigctld-state-freshness")
        try:
            await asyncio.sleep(interval * 12)
        finally:
            first.cancel()
            second.cancel()
            await asyncio.gather(first, second, return_exceptions=True)

    assert len(stamps) >= 3
    gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
    assert min(gaps) >= interval * 0.9, f"ticks overlapped: gaps={gaps}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_web_first", [True, False], ids=["web-first", "rigctld-first"]
)
async def test_freshness_driving_survives_the_first_seat_stopping(
    cancel_web_first: bool,
) -> None:
    """Ticking outlives the first cancellation, in either order.

    One of the two tasks holds the loop and the other waits for it.
    Cancelling in both orders covers both roles without the test having to
    depend on which task took which. Whichever goes first, the survivor
    keeps ticking; once both are cancelled, nothing ticks.
    """

    interval = 0.02
    service = StateFreshnessService(store=StateStore(), interval_seconds=interval)

    with _recorded_freshness_ticks() as stamps:
        web = asyncio.create_task(service.run(), name="web-state-freshness")
        rigctld = asyncio.create_task(service.run(), name="rigctld-state-freshness")
        first, second = (web, rigctld) if cancel_web_first else (rigctld, web)
        try:
            await asyncio.sleep(interval * 4)
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)

            after_first_stop = len(stamps)
            await asyncio.sleep(interval * 4)
            assert len(stamps) > after_first_stop, "ticking stopped with a task live"

            second.cancel()
            await asyncio.gather(second, return_exceptions=True)
            after_both_stopped = len(stamps)
            await asyncio.sleep(interval * 4)
            assert len(stamps) == after_both_stopped, "ticking outlived both tasks"
        finally:
            web.cancel()
            rigctld.cancel()
            await asyncio.gather(web, rigctld, return_exceptions=True)


def _tx_only_swr_profile(swr: FieldPath) -> RadioAcquisitionProfile:
    """One reconciliation-only ``tx_only`` global meter, no poll cadence."""

    return RadioAcquisitionProfile(
        provider="icom_civ",
        capabilities=(FieldCapability(path=swr, command_response_observable=True),),
        field_policies={swr: AcquisitionPolicy(tx_only=True)},
        default_policy=AcquisitionPolicy(),
    )


@pytest.mark.parametrize("tick_first", [True, False])
@pytest.mark.parametrize(
    ("transmitting", "expected_dispatchable"),
    [(False, 0), (True, 1)],
)
def test_both_tx_active_writers_agree_over_one_store(
    tick_first: bool,
    transmitting: bool,
    expected_dispatchable: int,
) -> None:
    """The tick and rigctld's drain cannot leave the cache in disagreement.

    ``AcquisitionScheduler.due_requests`` assigns the cached transmit fact
    before the dedup that makes request emission idempotent, so whichever
    writer runs last decides it. Both writers now derive that fact with
    ``derive_tx_active`` over the same canonical field, so neither ordering
    changes the dispatch gate.
    """

    clock = FreshnessClock(start=100.0)
    store = StateStore(freshness_clock=clock)
    swr = FieldPath.global_("meters", "swr")
    scheduler = AcquisitionScheduler(
        profile=_tx_only_swr_profile(swr), clock=FreshnessClock(start=100.0)
    )
    service = StateFreshnessService(store=store, scheduler=scheduler)

    store.apply(
        _observation(
            FieldPath.global_("tx_state", "ptt"),
            transmitting,
            at=100.0,
            max_age=1000.0,
        )
    )
    queued = scheduler.ensure_fresh(
        swr,
        max_age=2.0,
        priority=AcquisitionPriority.RECONCILIATION,
        reason="stale",
    )
    assert queued.status is AcquisitionStatus.QUEUED

    writers = [
        lambda: service.tick(now=100.0),
        lambda: scheduler.note_tx_active(derive_tx_active(store)),
    ]
    if not tick_first:
        writers.reverse()

    # After EVERY writer, not only after the last one: a reading that only
    # holds once both have run cannot tell "both agree" from "the second one
    # corrected the first".
    gate_after_each = []
    for writer in writers:
        writer()
        gate_after_each.append(len(scheduler.dispatchable_requests()))

    assert gate_after_each == [expected_dispatchable, expected_dispatchable]


# ---------------------------------------------------------------------------
# MOR-2280: the wall-clock meter flush moved from ``RadioPoller._send_query``
# into the freshness tick, and standalone rigctld gained the coalescer it
# releases from (F14, pinned in tests/test_rigctld_server.py).
# ---------------------------------------------------------------------------


def _radio_with_coalescer(
    coalescer: MeterObservationCoalescer, store: StateStore
) -> SimpleNamespace:
    """A radio double exposing the two attributes the flush reaches through."""

    return SimpleNamespace(
        _meter_observation_coalescer=coalescer,
        _civ_runtime=SimpleNamespace(
            flush_due_meter_observations=lambda *, now: coalescer.flush_due(
                store, now=now
            )
        ),
    )


def test_freshness_tick_releases_a_meter_sample_once_its_window_elapses() -> None:
    """The tick is what releases a burst's last sample.

    ``flush_due`` only releases a path whose latest pending sample has aged
    past its window, and the flush on arrival runs at that sample's own
    timestamp — so the newest sample of a burst is never due on arrival. Some
    clock-driven caller has to release it; since MOR-2280 that caller is the
    tick.
    """

    store = StateStore()
    swr = FieldPath.global_("meters", "swr")
    coalescer = MeterObservationCoalescer()
    radio = _radio_with_coalescer(coalescer, store)
    coalescer.record(
        _observation(swr, 1.4, at=100.0), MeterCoalescingPolicy(window_seconds=0.2)
    )
    service = StateFreshnessService(store=store, radio=radio)

    # Inside the window: held, and the store has never seen the path.
    service.tick(now=100.1)
    with pytest.raises(KeyError):
        store.snapshot().field(swr)

    # Past the window: the tick's own clock releases it into the store.
    service.tick(now=100.3)

    assert store.snapshot().field(swr).value == 1.4


def test_freshness_tick_passes_its_own_timestamp_to_the_meter_flush() -> None:
    """The flush is driven by the tick's clock, not by ``time.monotonic()``.

    A flush that took its own reading would release on wall-clock time while
    the caller drove the rest of the tick from a seeded clock.
    """

    store = StateStore()
    seen: list[float] = []
    radio = SimpleNamespace(
        _meter_observation_coalescer=MeterObservationCoalescer(),
        _civ_runtime=SimpleNamespace(
            flush_due_meter_observations=lambda *, now: seen.append(now)
        ),
    )
    service = StateFreshnessService(store=store, radio=radio)

    service.tick(now=812.5)

    assert seen == [812.5]


def test_freshness_tick_survives_a_failing_meter_flush() -> None:
    """A raising flush must not stop freshness decay.

    ``run()`` catches only ``CancelledError``, so an exception escaping the
    flush would end the loop that ages the store.
    """

    store = StateStore()
    radio = SimpleNamespace(
        _meter_observation_coalescer=MeterObservationCoalescer(),
        _civ_runtime=SimpleNamespace(
            flush_due_meter_observations=_raise_on_flush,
        ),
    )
    service = StateFreshnessService(store=store, radio=radio)

    assert service.tick(now=900.0) is not None


def _raise_on_flush(*, now: float) -> None:
    raise RuntimeError(f"flush failed at {now}")


def test_freshness_service_without_a_radio_still_ticks() -> None:
    """``radio`` is optional because a production path leaves it unset.

    ``web/server.py: WebServer.__init__`` builds this service before
    ``WebServer._bootstrap_state_acquisition`` runs, without a radio; that
    bootstrap returns without replacing it when no radio is attached, and
    ``web/web_startup.py: start_web_server`` starts the driver task either way.
    """

    store = StateStore()
    service = StateFreshnessService(store=store)

    assert service.tick(now=100.0) is not None


# ---------------------------------------------------------------------------
# Startup-gate defects
# ---------------------------------------------------------------------------

_MAIN_S_METER = FieldPath.receiver("main", "meters", "s_meter")
_SUB_S_METER = FieldPath.receiver("sub", "meters", "s_meter")


def _defect_scheduler() -> AcquisitionScheduler:
    """Two declared, non-``tx_only`` meter paths — the FTX-1 pair's shape."""

    return AcquisitionScheduler(
        profile=RadioAcquisitionProfile(
            provider="test_provider",
            capabilities=(
                FieldCapability(path=_MAIN_S_METER, polling=True),
                FieldCapability(path=_SUB_S_METER, polling=True),
            ),
            field_policies={
                _MAIN_S_METER: AcquisitionPolicy(
                    cadence_seconds=0.2, freshness_ttl_seconds=0.8
                ),
                _SUB_S_METER: AcquisitionPolicy(
                    cadence_seconds=0.2, freshness_ttl_seconds=0.8
                ),
            },
        )
    )


def _defect(label: str = "sub.s_meter") -> DeclaredCommandDefect:
    return DeclaredCommandDefect(
        label=label,
        paths=(_SUB_S_METER,),
        command="SM1{raw:03d};",
        frame="SM0048;",
        detail="Parse error",
    )


def test_a_recorded_defect_releases_no_path_from_the_unobserved_set() -> None:
    scheduler = _defect_scheduler()
    assert scheduler.unobserved_startup_paths(()) == (_MAIN_S_METER, _SUB_S_METER)

    scheduler.record_startup_defect(_defect())

    assert scheduler.unobserved_startup_paths(()) == (_MAIN_S_METER, _SUB_S_METER)
    assert scheduler.initial_acquisition_complete((_MAIN_S_METER,)) is False


def test_record_startup_defect_keeps_and_logs_the_first_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    scheduler = _defect_scheduler()
    assert scheduler.startup_defect is None
    first = _defect()

    with caplog.at_level(logging.ERROR, logger="rigplane.core.acquisition_scheduler"):
        scheduler.record_startup_defect(first)
        scheduler.record_startup_defect(_defect("main.s_meter"))

    assert scheduler.startup_defect is first
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert str(_SUB_S_METER) in message
    assert "SM1{raw:03d};" in message
    assert "SM0048;" in message


# ---------------------------------------------------------------------------
# available_when: the declared conditions under which a field exists at all
# ---------------------------------------------------------------------------

_AVAIL_TARGET = FieldPath.receiver("main", "operator_controls", "manual_notch_freq")
_AVAIL_MODE = FieldPath.active("main", "freq_mode", "mode")


def _availability_profile(*clauses: AvailabilityClause) -> RadioAcquisitionProfile:
    return _profile(
        (_AVAIL_MODE, _AVAIL_TARGET),
        field_policies={_AVAIL_TARGET: AcquisitionPolicy(available_when=clauses)},
    )


def _snapshot_of(values: dict[FieldPath, Any]) -> StateSnapshot:
    store = StateStore()
    for path, value in values.items():
        store.apply(_observation(path, value, at=1.0))
    return store.snapshot()


@pytest.mark.parametrize(
    ("operator", "operand", "holds", "contradicts"),
    [
        ("in", ["USB", "LSB"], "USB", "FM"),
        ("not_in", ["FM", "FM-N"], "USB", "FM"),
        ("equals", "USB", "USB", "FM"),
        ("max", 60_000_000, 14_074_000, 461_000_000),
        ("min", 60_000_000, 461_000_000, 14_074_000),
    ],
)
def test_resolve_available_when_separates_true_false_and_unobserved(
    operator: str,
    operand: Any,
    holds: Any,
    contradicts: Any,
) -> None:
    clause = AvailabilityClause(field=_AVAIL_MODE, operator=operator, value=operand)
    profile = _availability_profile(clause)

    assert resolve_available_when(profile, StateSnapshot.empty()) == {
        _AVAIL_TARGET: None
    }
    assert resolve_available_when(profile, _snapshot_of({_AVAIL_MODE: holds})) == {
        _AVAIL_TARGET: True
    }
    assert resolve_available_when(
        profile, _snapshot_of({_AVAIL_MODE: contradicts})
    ) == {_AVAIL_TARGET: False}


def test_bound_clauses_hold_at_the_bound() -> None:
    """``min``/``max`` are "at or above"/"at or below", per ``rigs/_schema.md``."""

    at_most = _availability_profile(
        AvailabilityClause(field=_AVAIL_MODE, operator="max", value=60_000_000)
    )
    at_least = _availability_profile(
        AvailabilityClause(field=_AVAIL_MODE, operator="min", value=60_000_000)
    )
    snapshot = _snapshot_of({_AVAIL_MODE: 60_000_000})

    assert resolve_available_when(at_most, snapshot) == {_AVAIL_TARGET: True}
    assert resolve_available_when(at_least, snapshot) == {_AVAIL_TARGET: True}


def test_a_bound_clause_against_a_non_numeric_value_reads_as_contradicted() -> None:
    profile = _availability_profile(
        AvailabilityClause(field=_AVAIL_MODE, operator="max", value=60_000_000)
    )

    assert resolve_available_when(profile, _snapshot_of({_AVAIL_MODE: "USB"})) == {
        _AVAIL_TARGET: False
    }


def test_resolve_available_when_ands_every_clause() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    profile = _profile(
        (_AVAIL_MODE, freq, _AVAIL_TARGET),
        field_policies={
            _AVAIL_TARGET: AcquisitionPolicy(
                available_when=(
                    AvailabilityClause(
                        field=_AVAIL_MODE, operator="not_in", value=["FM"]
                    ),
                    AvailabilityClause(field=freq, operator="max", value=60_000_000),
                )
            )
        },
    )

    both = _snapshot_of({_AVAIL_MODE: "USB", freq: 14_074_000})
    one_contradicted = _snapshot_of({_AVAIL_MODE: "USB", freq: 461_000_000})
    one_unobserved = _snapshot_of({_AVAIL_MODE: "USB"})

    assert resolve_available_when(profile, both) == {_AVAIL_TARGET: True}
    assert resolve_available_when(profile, one_contradicted) == {_AVAIL_TARGET: False}
    assert resolve_available_when(profile, one_unobserved) == {_AVAIL_TARGET: None}


def test_a_field_without_clauses_is_absent_from_the_resolution() -> None:
    profile = _profile(
        (_AVAIL_MODE, _AVAIL_TARGET),
        field_policies={_AVAIL_TARGET: AcquisitionPolicy()},
    )

    assert resolve_available_when(profile, _snapshot_of({_AVAIL_MODE: "USB"})) == {}


# MOR-5710: the profile's unavailable_reason is recorded only while the
# numeric-bound clauses are what excludes the field — an identity blocker
# (FTX-1 ATT's `active == "MAIN"` while SUB is active) must not inherit the
# bound's wording.
_REASON = UnavailableReason(code="aboveFrequency", limit_hz=60_000_000)
_REASON_FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
_REASON_ACTIVE = FieldPath.global_("slow_state", "active")


def _reason_profile() -> RadioAcquisitionProfile:
    return _profile(
        (_REASON_FREQ, _REASON_ACTIVE, _AVAIL_TARGET),
        field_policies={
            _AVAIL_TARGET: AcquisitionPolicy(
                available_when=(
                    AvailabilityClause(
                        field=_REASON_FREQ, operator="max", value=60_000_000
                    ),
                    AvailabilityClause(
                        field=_REASON_ACTIVE, operator="equals", value="MAIN"
                    ),
                ),
                unavailable_reason=_REASON,
            )
        },
    )


def test_unavailable_reason_is_recorded_only_for_bound_failures() -> None:
    profile = _reason_profile()

    # MAIN active at 432 MHz: the 60 MHz bound is what excludes the field.
    reasons: dict[FieldPath, UnavailableReason] = {}
    snapshot = _snapshot_of({_REASON_FREQ: 432_000_000, _REASON_ACTIVE: "MAIN"})
    assert resolve_available_when(profile, snapshot, unavailable_reasons=reasons) == {
        _AVAIL_TARGET: False
    }
    assert reasons == {_AVAIL_TARGET: _REASON}

    # SUB active: the identity clause blocks — the bound reason would lie.
    reasons = {}
    snapshot = _snapshot_of({_REASON_FREQ: 14_074_000, _REASON_ACTIVE: "SUB"})
    assert resolve_available_when(profile, snapshot, unavailable_reasons=reasons) == {
        _AVAIL_TARGET: False
    }
    assert reasons == {}

    # Both clauses hold: nothing to explain.
    reasons = {}
    snapshot = _snapshot_of({_REASON_FREQ: 14_074_000, _REASON_ACTIVE: "MAIN"})
    assert resolve_available_when(profile, snapshot, unavailable_reasons=reasons) == {
        _AVAIL_TARGET: True
    }
    assert reasons == {}


def _fm_absent_scheduler() -> AcquisitionScheduler:
    return AcquisitionScheduler(
        profile=_availability_profile(
            AvailabilityClause(field=_AVAIL_MODE, operator="not_in", value=["FM"])
        )
    )


def test_startup_domain_drops_a_field_its_condition_contradicts() -> None:
    scheduler = _fm_absent_scheduler()
    availability = resolve_available_when(
        scheduler._profile, _snapshot_of({_AVAIL_MODE: "FM"})
    )

    assert scheduler.unobserved_startup_paths((_AVAIL_MODE,)) == (_AVAIL_TARGET,)
    assert (
        scheduler.unobserved_startup_paths((_AVAIL_MODE,), availability=availability)
        == ()
    )


def test_startup_domain_keeps_a_field_whose_condition_is_unobserved() -> None:
    """MOR-2803: unknown counts as available — an unread clause source keeps
    the conditional field outstanding instead of silently dropping it from
    the startup gate (mirrors the ``_due_poll_groups`` ``None`` rule)."""

    scheduler = _fm_absent_scheduler()
    availability = resolve_available_when(scheduler._profile, StateSnapshot.empty())

    assert availability == {_AVAIL_TARGET: None}
    assert scheduler.unobserved_startup_paths((), availability=availability) == (
        _AVAIL_MODE,
        _AVAIL_TARGET,
    )


def test_startup_domain_keeps_a_field_whose_condition_holds() -> None:
    scheduler = _fm_absent_scheduler()
    availability = resolve_available_when(
        scheduler._profile, _snapshot_of({_AVAIL_MODE: "USB"})
    )

    assert scheduler.unobserved_startup_paths(
        (_AVAIL_MODE,), availability=availability
    ) == (_AVAIL_TARGET,)


_AVAIL_FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
_AVAIL_ATT = FieldPath.receiver("main", "operator_controls", "att")


def _ftx1_freshness_service(store: StateStore) -> StateFreshnessService:
    acquisition = get_radio_profile("FTX-1").state_acquisition
    assert acquisition is not None
    return StateFreshnessService(
        store=store,
        scheduler=AcquisitionScheduler(profile=acquisition),
    )


def test_tick_discards_a_stored_field_once_its_mode_clause_is_contradicted() -> None:
    """Observed under a holding clause, removed when the mode flips against it.

    Ageing alone leaves the entry in place, so the last reading stays
    deliverable; removing it is what ends delivery.
    """

    store = StateStore()
    service = _ftx1_freshness_service(store)
    store.apply(_observation(_AVAIL_MODE, "USB", at=1.0))
    store.apply(_observation(_AVAIL_TARGET, 1500, at=1.0))

    service.tick(now=1.0)
    assert store.snapshot().field(_AVAIL_TARGET).value == 1500

    store.apply(_observation(_AVAIL_MODE, "FM", at=2.0))
    revision_before = store.snapshot().state_revision
    service.tick(now=2.0)

    after_flip = store.snapshot()
    with pytest.raises(KeyError):
        after_flip.field(_AVAIL_TARGET)
    assert after_flip.state_revision > revision_before

    store.apply(_observation(_AVAIL_MODE, "USB", at=3.0))
    service.tick(now=3.0)
    store.apply(_observation(_AVAIL_TARGET, 1600, at=3.0))
    service.tick(now=3.0)

    assert store.snapshot().field(_AVAIL_TARGET).value == 1600


def test_tick_keeps_a_stored_field_whose_clause_source_is_unobserved() -> None:
    """Unknown is not absent: nothing has established the rig lacks the field."""

    store = StateStore()
    service = _ftx1_freshness_service(store)
    store.apply(_observation(_AVAIL_TARGET, 1500, at=1.0))

    service.tick(now=1.0)

    assert store.snapshot().field(_AVAIL_TARGET).value == 1500


def test_tick_never_discards_a_field_the_profile_declares_unconditionally() -> None:
    preamp = FieldPath.receiver("main", "operator_controls", "preamp")
    store = StateStore()
    service = _ftx1_freshness_service(store)
    store.apply(_observation(_AVAIL_MODE, "FM", at=1.0))
    store.apply(_observation(_AVAIL_FREQ, 461_550_000, at=1.0))
    store.apply(_observation(preamp, 1, at=1.0))

    service.tick(now=1.0)

    assert store.snapshot().field(preamp).value == 1


def test_due_requests_skips_a_group_whose_paths_are_all_unavailable() -> None:
    """A cadence group every clause contradicts is not dispatched (MOR-2748).

    ``availability.get(path, True) is False`` -- resolved by
    :func:`resolve_available_when` -- is the only gate; ``None`` (a clause
    source nobody observed yet) never skips a group.
    """

    scheduler = _fm_absent_scheduler()
    blocked = resolve_available_when(
        scheduler._profile, _snapshot_of({_AVAIL_MODE: "FM"})
    )
    assert blocked == {_AVAIL_TARGET: False}

    requests = scheduler.due_requests(availability=blocked)
    assert all(_AVAIL_TARGET not in request.paths for request in requests)

    # Available again: the same group is due at its normal cadence.
    allowed = resolve_available_when(
        scheduler._profile, _snapshot_of({_AVAIL_MODE: "USB"})
    )
    requests = scheduler.due_requests(availability=allowed)
    assert any(_AVAIL_TARGET in request.paths for request in requests)


def test_due_requests_dispatches_a_group_while_one_path_is_available() -> None:
    """The whole group dispatches when at least one path holds (MOR-2748).

    Two same-receiver operator-controls fields share the group key, so one
    resolved ``False`` path does not withhold the group; the gate fires only
    when EVERY path resolves ``False``.
    """

    shape = FieldPath.receiver("main", "operator_controls", "filter_shape")
    notch = FieldPath.receiver("main", "operator_controls", "manual_notch_width")
    mode = FieldPath.active("main", "freq_mode", "mode")
    # identical policy values for both paths -> one cadence group
    policy = AcquisitionPolicy(
        available_when=(
            AvailabilityClause(field=mode, operator="not_in", value=["FM"]),
        )
    )
    profile = _profile(
        (mode, shape, notch),
        field_policies={shape: policy, notch: policy},
    )
    scheduler = AcquisitionScheduler(profile=profile, clock=FreshnessClock(start=100.0))
    mixed = {shape: False, notch: True}

    requests = scheduler.due_requests(availability=mixed)

    dispatched = {path for request in requests for path in request.paths}
    assert {shape, notch} <= dispatched


_IC7610_MAIN_SHAPE = FieldPath.receiver("main", "operator_controls", "filter_shape")
_IC7610_SUB_SHAPE = FieldPath.receiver("sub", "operator_controls", "filter_shape")


def _ic7610_scheduler_availability(
    main_mode: str | None,
    sub_mode: str | None,
) -> tuple[
    AcquisitionScheduler,
    dict[FieldPath, bool | None],
]:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None
    scheduler = AcquisitionScheduler(profile=acquisition)
    store = StateStore()
    at = time.monotonic()
    for receiver, mode in (("main", main_mode), ("sub", sub_mode)):
        if mode is None:
            continue
        store.apply(
            _observation(FieldPath.active(receiver, "freq_mode", "mode"), mode, at=at)
        )
    return (
        scheduler,
        resolve_available_when(scheduler._profile, store.snapshot()),
    )


def _ic7610_due_and_sent(
    scheduler: AcquisitionScheduler,
    availability: dict[FieldPath, bool | None],
) -> tuple[tuple[AcquisitionRequest, ...], list[Any]]:
    executor, sent = recording_executor(get_radio_profile("IC-7610"))
    requests = scheduler.due_requests(availability=availability)
    for request in requests:
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()
    return requests, sent


def test_ic7610_main_filter_shape_read_is_gated_by_main_mode() -> None:
    """MAIN in RTTY: no MAIN `16 56` read; MAIN back in USB: it fires (MOR-2748).

    The IC-7610 Basic Manual specifies the IF filter shape for SSB/CW, and on
    the bench the radio answered the read with a bare NG in RTTY (MOR-2733).
    """

    # MAIN RTTY / SUB USB: MAIN's shape is withheld, SUB's is due.
    scheduler, availability = _ic7610_scheduler_availability("RTTY", "USB")
    requests, sent = _ic7610_due_and_sent(scheduler, availability)
    dispatched = {path for request in requests for path in request.paths}
    assert _IC7610_MAIN_SHAPE not in dispatched
    assert _IC7610_SUB_SHAPE in dispatched
    assert acquisition_query(0x16, sub=0x56, receiver=0) not in sent
    assert acquisition_query(0x16, sub=0x56, receiver=1) in sent

    # MAIN USB: the MAIN 16 56 read is due again.
    scheduler, availability = _ic7610_scheduler_availability("USB", "RTTY")
    requests, sent = _ic7610_due_and_sent(scheduler, availability)
    dispatched = {path for request in requests for path in request.paths}
    assert _IC7610_MAIN_SHAPE in dispatched
    assert acquisition_query(0x16, sub=0x56, receiver=0) in sent


def test_ic7610_sub_filter_shape_read_is_gated_by_sub_mode() -> None:
    """SUB's shape gates on SUB's mode independently of MAIN's (MOR-2748)."""

    scheduler, availability = _ic7610_scheduler_availability("USB", "RTTY")
    requests, sent = _ic7610_due_and_sent(scheduler, availability)
    dispatched = {path for request in requests for path in request.paths}
    assert _IC7610_SUB_SHAPE not in dispatched
    assert _IC7610_MAIN_SHAPE in dispatched
    assert acquisition_query(0x16, sub=0x56, receiver=1) not in sent
    assert acquisition_query(0x16, sub=0x56, receiver=0) in sent

    scheduler, availability = _ic7610_scheduler_availability("RTTY", "USB")
    requests, sent = _ic7610_due_and_sent(scheduler, availability)
    dispatched = {path for request in requests for path in request.paths}
    assert _IC7610_SUB_SHAPE in dispatched
    assert acquisition_query(0x16, sub=0x56, receiver=1) in sent


_IC705_FM_POLLED = (
    FieldPath.receiver("main", "operator_controls", "pbt_inner"),
    FieldPath.receiver("main", "operator_controls", "pbt_outer"),
    FieldPath.receiver("main", "operator_controls", "manual_notch_width"),
)
_IC705_FM_SHAPE = FieldPath.receiver("main", "operator_controls", "filter_shape")
_IC705_FM_QUERIES = (
    acquisition_query(0x14, sub=0x07, receiver=0),
    acquisition_query(0x14, sub=0x08, receiver=0),
    acquisition_query(0x16, sub=0x57, receiver=0),
)


def _ic705_scheduler_availability(
    main_mode: str,
) -> tuple[
    AcquisitionScheduler,
    dict[FieldPath, bool | None],
]:
    acquisition = load_rig(RIGS_DIR / "ic705.toml").to_profile().state_acquisition
    assert acquisition is not None
    scheduler = AcquisitionScheduler(profile=acquisition)
    store = StateStore()
    at = time.monotonic()
    store.apply(
        _observation(FieldPath.active("main", "freq_mode", "mode"), main_mode, at=at)
    )
    return (
        scheduler,
        resolve_available_when(scheduler._profile, store.snapshot()),
    )


def _ic705_due_and_sent(
    scheduler: AcquisitionScheduler,
    availability: dict[FieldPath, bool | None],
) -> tuple[tuple[AcquisitionRequest, ...], list[Any]]:
    executor, sent = recording_executor(get_radio_profile("IC-705"))
    requests = scheduler.due_requests(availability=availability)
    for request in requests:
        execution = asyncio.run(
            executor.execute(request, already_sent_paths=frozenset())
        )
        assert execution.failed_paths == ()
    return requests, sent


def test_ic705_fm_absent_reads_are_gated_by_main_mode() -> None:
    """MAIN in FM: no 14 07/08 or 16 57 reads; MAIN back in USB: they fire (MOR-3630).

    The bench probe NAKed the PBT, notch-width, filter-shape, filter-width
    and AGC-time reads in FM (tests/fixtures/ic705/README.md). The width
    keeps its declared FM publication (MOR-2503) and the AGC time stays
    undeclared (MOR-2915), so the clause covers the other four. The
    filter-shape read is on demand rather than polled, so only its
    resolution is asserted here.
    """

    scheduler, availability = _ic705_scheduler_availability("FM")
    for path in (*_IC705_FM_POLLED, _IC705_FM_SHAPE):
        assert availability[path] is False, path
    requests, sent = _ic705_due_and_sent(scheduler, availability)
    dispatched = {path for request in requests for path in request.paths}
    for path in _IC705_FM_POLLED:
        assert path not in dispatched, path
    for query in _IC705_FM_QUERIES:
        assert query not in sent, query

    scheduler, availability = _ic705_scheduler_availability("USB")
    for path in (*_IC705_FM_POLLED, _IC705_FM_SHAPE):
        assert availability[path] is True, path
    requests, sent = _ic705_due_and_sent(scheduler, availability)
    dispatched = {path for request in requests for path in request.paths}
    for path in _IC705_FM_POLLED:
        assert path in dispatched, path
    for query in _IC705_FM_QUERIES:
        assert query in sent, query


_IC705_FM_SHAPE_QUERY = acquisition_query(0x16, sub=0x56, receiver=0)
_IC705_FM_MODE = FieldPath.active("main", "freq_mode", "mode")


def _ic705_live_service() -> tuple[
    StateStore,
    FreshnessClock,
    AcquisitionScheduler,
    StateFreshnessService,
]:
    acquisition = load_rig(RIGS_DIR / "ic705.toml").to_profile().state_acquisition
    assert acquisition is not None
    clock = FreshnessClock(start=1000.0)
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    service = StateFreshnessService(store=store, scheduler=scheduler)
    return store, clock, scheduler, service


def test_ic705_prime_skips_fm_contradicted_reads_then_reacquires_in_usb() -> None:
    """MOR-3630 finding 1: priming honours ``available_when`` across USB→FM→USB.

    One scheduler plus its freshness service drives the whole journey while
    a recording executor captures the actual dispatched queries. In USB the
    on-demand filter-shape read (16 56) goes out and its answer is kept.
    After the MAIN mode flips to FM the freshness tick discards the FM-NAKed
    values, and two full prime windows must neither queue nor send any of
    the contradicted reads — on the old code the shape prime re-queues here
    and 16 56 goes out in FM, where the bench probe NAKed it
    (tests/fixtures/ic705/README.md), leaving it unobserved and retried
    forever. Returning to USB re-primes the shape read and the answer
    recovers the value.
    """

    store, clock, scheduler, service = _ic705_live_service()
    executor, sent = recording_executor(get_radio_profile("IC-705"))
    contradicted = (*_IC705_FM_POLLED, _IC705_FM_SHAPE)
    forbidden_queries = (*_IC705_FM_QUERIES, _IC705_FM_SHAPE_QUERY)
    seen_ids: set[str] = set()

    def dispatch_new() -> tuple[list[AcquisitionRequest], list[AcquisitionQuery]]:
        dispatched: list[AcquisitionRequest] = []
        base = len(sent)
        for request in scheduler.dispatchable_requests():
            if request.id in seen_ids:
                continue
            seen_ids.add(request.id)
            asyncio.run(executor.execute(request, already_sent_paths=frozenset()))
            dispatched.append(request)
        return dispatched, list(sent[base:])

    def settle(dispatched: list[AcquisitionRequest], shape_value: int | None) -> None:
        for request in dispatched:
            if shape_value is not None and _IC705_FM_SHAPE in request.paths:
                change = store.apply(
                    _observation(_IC705_FM_SHAPE, shape_value, at=clock.now())
                )
                scheduler.record_acquisition_result(request, change)
            else:
                scheduler.record_acquisition_failure(
                    request, reason="test-consumed", now=clock.now()
                )

    def pending_contradicted() -> set[FieldPath]:
        return {
            path
            for request in scheduler.pending_requests()
            for path in request.paths
            if path in contradicted
        }

    # USB: the shape prime must go out on the wire and its answer sticks.
    store.apply(_observation(_IC705_FM_MODE, "USB", at=clock.now()))
    for _ in range(60):
        service.tick(now=clock.now())
        dispatched, _ = dispatch_new()
        shape_requests = [
            request for request in dispatched if _IC705_FM_SHAPE in request.paths
        ]
        if shape_requests:
            settle(dispatched, 1)
            break
        settle(dispatched, None)
        clock.advance(5.1)
    else:
        pytest.fail("USB prime never dispatched the filter-shape read")
    assert store.snapshot().field(_IC705_FM_SHAPE).value == 1

    # FM: the tick discards the FM-NAKed values; two prime windows after
    # the discard must queue nothing contradicted and send none of the
    # forbidden queries.
    store.apply(_observation(_IC705_FM_MODE, "FM", at=clock.now()))
    for _ in range(3):
        clock.advance(5.1)
        service.tick(now=clock.now())
        _, fm_sent = dispatch_new()
        assert pending_contradicted() == set()
        assert not (set(fm_sent) & set(forbidden_queries)), fm_sent
    assert _IC705_FM_SHAPE not in {field.path for field in store.snapshot().fields}

    # USB again: the shape prime re-fires on the wire and the answer
    # recovers the value through the same observation path.
    store.apply(_observation(_IC705_FM_MODE, "USB", at=clock.now()))
    for _ in range(60):
        clock.advance(5.1)
        service.tick(now=clock.now())
        dispatched, usb_sent = dispatch_new()
        shape_requests = [
            request for request in dispatched if _IC705_FM_SHAPE in request.paths
        ]
        if shape_requests:
            assert _IC705_FM_SHAPE_QUERY in usb_sent
            settle(dispatched, 1)
            break
        settle(dispatched, None)
    else:
        pytest.fail("USB return never re-primed the filter-shape read")
    assert store.snapshot().field(_IC705_FM_SHAPE).value == 1


def test_availability_resolves_a_clause_source_stored_under_the_other_receiver_id() -> (
    None
):
    """MOR-3630 round 3 finding 2: CI-V ingress spells MAIN ``receiver.0``.

    The profile declares ``available_when`` over ``receiver.main...``; the
    production ingress stores the same receiver as ``receiver.0...``
    (``runtime/_civ_rx.py: CivRuntime._receiver_context``). A clause source
    stored under the other spelling must resolve, or no receiver-sourced
    condition ever holds or fails on a real radio.
    """

    acquisition = load_rig(RIGS_DIR / "ic705.toml").to_profile().state_acquisition
    assert acquisition is not None
    ingress_mode = FieldPath.active("0", "freq_mode", "mode")

    in_fm = resolve_available_when(acquisition, _snapshot_of({ingress_mode: "FM"}))
    in_usb = resolve_available_when(acquisition, _snapshot_of({ingress_mode: "USB"}))

    for path in (*_IC705_FM_POLLED, _IC705_FM_SHAPE):
        assert in_fm[path] is False, path
        assert in_usb[path] is True, path


def test_tick_discards_a_value_stored_under_the_other_receiver_id() -> None:
    """MOR-3630 round 3 finding 2: the discard removes the stored spelling.

    The value lives at ``receiver.0.operator_controls.pbt_inner`` while the
    profile's policy key (and so the availability map) says ``receiver.main``.
    """

    acquisition = load_rig(RIGS_DIR / "ic705.toml").to_profile().state_acquisition
    assert acquisition is not None
    clock = FreshnessClock(start=1000.0)
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    service = StateFreshnessService(store=store, scheduler=scheduler)
    stored_mode = FieldPath.active("0", "freq_mode", "mode")
    stored_pbt = FieldPath.receiver("0", "operator_controls", "pbt_inner")
    store.apply(_observation(stored_mode, "FM", at=clock.now()))
    store.apply(_observation(stored_pbt, 128, at=clock.now()))

    service.tick(now=clock.now())

    assert stored_pbt not in {field.path for field in store.snapshot().fields}
    assert stored_mode in {field.path for field in store.snapshot().fields}


def _dispatchable_paths(scheduler: AcquisitionScheduler) -> set[FieldPath]:
    return {
        path for request in scheduler.dispatchable_requests() for path in request.paths
    }


def _pending_paths(scheduler: AcquisitionScheduler) -> set[FieldPath]:
    return {path for request in scheduler.pending_requests() for path in request.paths}


def _ic705_queued_in_usb() -> tuple[AcquisitionScheduler, StateSnapshot, StateSnapshot]:
    """An IC-705 scheduler with the FM-contradicted reads queued while MAIN is USB."""

    acquisition = load_rig(RIGS_DIR / "ic705.toml").to_profile().state_acquisition
    assert acquisition is not None
    scheduler = AcquisitionScheduler(
        profile=acquisition, clock=FreshnessClock(start=100.0)
    )
    usb = _snapshot_of({_IC705_FM_MODE: "USB"})
    fm = _snapshot_of({_IC705_FM_MODE: "FM"})
    scheduler.due_requests(availability=resolve_available_when(acquisition, usb))
    scheduler.prime_unobserved((), limit=1000)
    return scheduler, usb, fm


def test_dispatch_withholds_reads_queued_before_the_mode_flipped_to_fm() -> None:
    """MOR-3630 round 3 finding 1: eligibility is enforced at DISPATCH too.

    The reads are queued while MAIN is USB (the cadence poll of the PBT and
    notch width, the on-demand prime of the filter shape). The mode then
    reads FM before the drain gets to them. Priming and demand already skip
    a contradicted path; a request queued earlier must not reach the wire
    either, or the radio NAKs it and the NAK enters timeout accounting. The
    request stays pending, and goes out again once the mode is USB.
    """

    scheduler, usb, fm = _ic705_queued_in_usb()
    contradicted = {*_IC705_FM_POLLED, _IC705_FM_SHAPE}
    scheduler.note_availability(usb)
    assert contradicted <= _dispatchable_paths(scheduler)

    scheduler.note_availability(fm)
    assert _dispatchable_paths(scheduler).isdisjoint(contradicted)
    assert contradicted <= _pending_paths(scheduler)
    executor, sent = recording_executor(get_radio_profile("IC-705"))
    for request in scheduler.dispatchable_requests():
        asyncio.run(executor.execute(request, already_sent_paths=frozenset()))
    assert not set(sent) & {*_IC705_FM_QUERIES, _IC705_FM_SHAPE_QUERY}

    scheduler.note_availability(usb)
    assert contradicted <= _dispatchable_paths(scheduler)


def test_resumed_external_cat_requests_honour_the_current_mode() -> None:
    """MOR-3630 round 3 finding 1: deferred requests re-queue into the same gate."""

    scheduler, usb, fm = _ic705_queued_in_usb()
    contradicted = {*_IC705_FM_POLLED, _IC705_FM_SHAPE}
    scheduler.pause_external_cat(owner="wsjtx", reason="test")
    scheduler.note_availability(fm)
    scheduler.resume_external_cat()
    assert _dispatchable_paths(scheduler).isdisjoint(contradicted)

    scheduler.note_availability(usb)
    assert contradicted <= _dispatchable_paths(scheduler)


def test_dispatch_gate_does_not_withhold_explicit_reads() -> None:
    """A caller-owned read is never withheld by the gate.

    Same rule as the ``tx_only`` gate: only automatic traffic (background
    cadence and priming, reconciliation hints) is gated; a request a caller
    asked for by name goes out and settles with the radio's own answer.
    """

    acquisition = load_rig(RIGS_DIR / "ic705.toml").to_profile().state_acquisition
    assert acquisition is not None
    scheduler = AcquisitionScheduler(profile=acquisition)
    scheduler.note_availability(_snapshot_of({_IC705_FM_MODE: "FM"}))

    result = scheduler.ensure_fresh(
        (_IC705_FM_SHAPE,),
        max_age=1.0,
        priority=AcquisitionPriority.USER,
        reason="user-read",
    )

    assert result.status is AcquisitionStatus.QUEUED
    assert _IC705_FM_SHAPE in _dispatchable_paths(scheduler)


def test_dispatch_gate_applies_to_another_conditional_profile() -> None:
    """IC-7610: MAIN's shape read queued in USB is withheld once MAIN reads RTTY."""

    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None
    scheduler = AcquisitionScheduler(
        profile=acquisition, clock=FreshnessClock(start=100.0)
    )
    both_usb = _snapshot_of(
        {
            FieldPath.active("main", "freq_mode", "mode"): "USB",
            FieldPath.active("sub", "freq_mode", "mode"): "USB",
        }
    )
    main_rtty = _snapshot_of(
        {
            FieldPath.active("main", "freq_mode", "mode"): "RTTY",
            FieldPath.active("sub", "freq_mode", "mode"): "USB",
        }
    )
    scheduler.due_requests(availability=resolve_available_when(acquisition, both_usb))
    scheduler.note_availability(both_usb)
    assert {_IC7610_MAIN_SHAPE, _IC7610_SUB_SHAPE} <= _dispatchable_paths(scheduler)

    scheduler.note_availability(main_rtty)
    dispatchable = _dispatchable_paths(scheduler)
    assert _IC7610_MAIN_SHAPE not in dispatchable
    assert _IC7610_SUB_SHAPE in dispatchable

    scheduler.note_availability(both_usb)
    assert _IC7610_MAIN_SHAPE in _dispatchable_paths(scheduler)


def test_tick_discards_the_attenuator_above_the_declared_band_bound() -> None:
    store = StateStore()
    service = _ftx1_freshness_service(store)
    store.apply(_observation(_AVAIL_FREQ, 461_550_000, at=1.0))
    store.apply(_observation(_AVAIL_ATT, 12, at=1.0))

    service.tick(now=1.0)

    with pytest.raises(KeyError):
        store.snapshot().field(_AVAIL_ATT)


def test_tick_keeps_the_attenuator_below_the_declared_band_bound() -> None:
    store = StateStore()
    service = _ftx1_freshness_service(store)
    store.apply(_observation(_AVAIL_FREQ, 14_074_000, at=1.0))
    store.apply(_observation(_AVAIL_ATT, 12, at=1.0))

    service.tick(now=1.0)

    assert store.snapshot().field(_AVAIL_ATT).value == 12


_AVAIL_PTT = FieldPath.global_("tx_state", "ptt")
_TX_METERS = (
    FieldPath.global_("meters", "alc"),
    FieldPath.global_("meters", "power"),
    FieldPath.global_("meters", "swr"),
    FieldPath.global_("meters", "comp"),
)


def test_tick_keeps_the_transmit_meters_while_ptt_reads_true() -> None:
    store = StateStore()
    service = _ftx1_freshness_service(store)
    store.apply(_observation(_AVAIL_PTT, True, at=1.0))
    for path in _TX_METERS:
        store.apply(_observation(path, 1.0, at=1.0))

    service.tick(now=1.0)

    snapshot = store.snapshot()
    assert [snapshot.field(path).value for path in _TX_METERS] == [1.0] * 4


def test_tick_discards_every_transmit_meter_on_dekey() -> None:
    """Dekey removes the four TX meters; a later key-down re-populates them.

    Ageing alone leaves the last reading in the store and deliverable, so
    removal is what stops a receive-time face from drawing it.
    """

    store = StateStore()
    service = _ftx1_freshness_service(store)
    store.apply(_observation(_AVAIL_PTT, True, at=1.0))
    for path in _TX_METERS:
        store.apply(_observation(path, 1.0, at=1.0))
    service.tick(now=1.0)

    store.apply(_observation(_AVAIL_PTT, False, at=2.0))
    revision_before = store.snapshot().state_revision
    service.tick(now=2.0)

    after_dekey = store.snapshot()
    for path in _TX_METERS:
        with pytest.raises(KeyError):
            after_dekey.field(path)
    assert after_dekey.state_revision > revision_before

    store.apply(_observation(_AVAIL_PTT, True, at=3.0))
    for path in _TX_METERS:
        store.apply(_observation(path, 2.0, at=3.0))
    service.tick(now=3.0)

    rekeyed = store.snapshot()
    assert [rekeyed.field(path).value for path in _TX_METERS] == [2.0] * 4


def test_tick_keeps_the_transmit_meters_while_ptt_is_unobserved() -> None:
    """Unknown is not false: nothing has established the rig is receiving."""

    store = StateStore()
    service = _ftx1_freshness_service(store)
    for path in _TX_METERS:
        store.apply(_observation(path, 1.0, at=1.0))

    service.tick(now=1.0)

    snapshot = store.snapshot()
    assert [snapshot.field(path).value for path in _TX_METERS] == [1.0] * 4


def _ic7300_freshness_service(store: StateStore) -> StateFreshnessService:
    acquisition = get_radio_profile("IC-7300").state_acquisition
    assert acquisition is not None
    return StateFreshnessService(
        store=store,
        scheduler=AcquisitionScheduler(profile=acquisition),
    )


def test_tick_keeps_the_ic7300_transmit_meters_while_ptt_reads_true() -> None:
    store = StateStore()
    service = _ic7300_freshness_service(store)
    store.apply(_observation(_AVAIL_PTT, True, at=1.0))
    for path in _TX_METERS:
        store.apply(_observation(path, 1.0, at=1.0))

    service.tick(now=1.0)

    snapshot = store.snapshot()
    assert [snapshot.field(path).value for path in _TX_METERS] == [1.0] * 4


def test_tick_discards_every_ic7300_transmit_meter_on_dekey() -> None:
    """Dekey removes the four TX meters; a later key-down re-populates them.

    Ageing alone leaves the last reading in the store and deliverable, so
    removal is what stops a receive-time face from drawing it.
    """

    store = StateStore()
    service = _ic7300_freshness_service(store)
    store.apply(_observation(_AVAIL_PTT, True, at=1.0))
    for path in _TX_METERS:
        store.apply(_observation(path, 1.0, at=1.0))
    service.tick(now=1.0)

    store.apply(_observation(_AVAIL_PTT, False, at=2.0))
    revision_before = store.snapshot().state_revision
    service.tick(now=2.0)

    after_dekey = store.snapshot()
    for path in _TX_METERS:
        with pytest.raises(KeyError):
            after_dekey.field(path)
    assert after_dekey.state_revision > revision_before

    store.apply(_observation(_AVAIL_PTT, True, at=3.0))
    for path in _TX_METERS:
        store.apply(_observation(path, 2.0, at=3.0))
    service.tick(now=3.0)

    rekeyed = store.snapshot()
    assert [rekeyed.field(path).value for path in _TX_METERS] == [2.0] * 4


def test_tick_keeps_the_ic7300_transmit_meters_while_ptt_is_unobserved() -> None:
    """Unknown is not false: nothing has established the rig is receiving."""

    store = StateStore()
    service = _ic7300_freshness_service(store)
    for path in _TX_METERS:
        store.apply(_observation(path, 1.0, at=1.0))

    service.tick(now=1.0)

    snapshot = store.snapshot()
    assert [snapshot.field(path).value for path in _TX_METERS] == [1.0] * 4


def _ic7610_freshness_service(store: StateStore) -> StateFreshnessService:
    acquisition = get_radio_profile("IC-7610").state_acquisition
    assert acquisition is not None
    return StateFreshnessService(
        store=store,
        scheduler=AcquisitionScheduler(profile=acquisition),
    )


def test_tick_discards_every_ic7610_transmit_meter_on_dekey() -> None:
    """MOR-2540: dekey removes the four TX meters on the LAN profile too.

    Same shape as the IC-7300 pin above: ageing alone would leave the last
    reading deliverable, so removal is what stops a receive-time face from
    drawing it.
    """

    store = StateStore()
    service = _ic7610_freshness_service(store)
    store.apply(_observation(_AVAIL_PTT, True, at=1.0))
    for path in _TX_METERS:
        store.apply(_observation(path, 1.0, at=1.0))
    service.tick(now=1.0)

    store.apply(_observation(_AVAIL_PTT, False, at=2.0))
    revision_before = store.snapshot().state_revision
    service.tick(now=2.0)

    after_dekey = store.snapshot()
    for path in _TX_METERS:
        with pytest.raises(KeyError):
            after_dekey.field(path)
    assert after_dekey.state_revision > revision_before

    store.apply(_observation(_AVAIL_PTT, True, at=3.0))
    for path in _TX_METERS:
        store.apply(_observation(path, 2.0, at=3.0))
    service.tick(now=3.0)

    rekeyed = store.snapshot()
    assert [rekeyed.field(path).value for path in _TX_METERS] == [2.0] * 4


def test_an_answer_during_execute_may_be_credited_from_the_pass_clock() -> None:
    """MOR-2617: early paths of a multi-path send answer before record_dispatch."""

    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]))
    result = scheduler.ensure_fresh(
        freq, max_age=5.0, priority="user", reason="post_write_readback"
    )
    assert result.request is not None
    request_id = result.request.id

    scheduler.note_execute_started(request_id, now=10.0)
    assert scheduler.may_credit(result.request, observation_timestamp=10.05) is True
    assert scheduler.may_credit(result.request, observation_timestamp=9.9) is False

    scheduler.note_execute_finished(request_id)
    assert scheduler.may_credit(result.request, observation_timestamp=10.05) is False

    scheduler.note_execute_started(request_id)
    assert scheduler.may_credit(result.request, observation_timestamp=10.05) is False


def test_a_never_dispatched_request_may_not_be_credited() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]))
    result = scheduler.ensure_fresh(
        freq, max_age=5.0, priority="user", reason="post_write_readback"
    )
    assert result.request is not None

    assert scheduler.may_credit(result.request, observation_timestamp=100.0) is False


def test_a_dispatched_request_may_be_credited_only_from_that_dispatch_on() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]))
    result = scheduler.ensure_fresh(
        freq, max_age=5.0, priority="user", reason="post_write_readback"
    )
    assert result.request is not None
    scheduler.record_dispatch(result.request.id, paths=(freq,), now=50.0)

    assert scheduler.may_credit(result.request, observation_timestamp=49.999) is False
    assert scheduler.may_credit(result.request, observation_timestamp=50.0) is True
    assert scheduler.may_credit(result.request, observation_timestamp=50.001) is True


def test_re_dispatching_a_coalesced_request_advances_its_dispatch_time() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    scheduler = AcquisitionScheduler(profile=_profile([freq, mode]))
    first = scheduler.ensure_fresh(
        freq, max_age=5.0, priority="background", reason="policy-cadence"
    )
    assert first.request is not None
    scheduler.record_dispatch(first.request.id, paths=(freq,), now=50.0)
    coalesced = scheduler.ensure_fresh(
        freq, max_age=5.0, priority="user", reason="post_write_readback"
    )
    assert coalesced.request is not None
    assert coalesced.request.id == first.request.id

    # The coalesced request carries the first dispatch until it is sent again.
    assert scheduler.may_credit(coalesced.request, observation_timestamp=60.0) is True
    scheduler.record_dispatch(coalesced.request.id, paths=(freq,), now=70.0)
    assert scheduler.may_credit(coalesced.request, observation_timestamp=60.0) is False
    assert scheduler.may_credit(coalesced.request, observation_timestamp=70.0) is True


def test_dispatch_time_is_tracked_per_path_of_one_request() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    scheduler = AcquisitionScheduler(profile=_profile([freq, mode]))
    result = scheduler.ensure_fresh(
        (freq, mode), max_age=5.0, priority="background", reason="policy-cadence"
    )
    assert result.request is not None
    scheduler.record_dispatch(result.request.id, paths=(freq,), now=50.0)
    scheduler.record_dispatch(result.request.id, paths=(mode,), now=70.0)

    freq_only = replace(result.request, paths=(freq,))
    mode_only = replace(result.request, paths=(mode,))
    assert scheduler.may_credit(freq_only, observation_timestamp=60.0) is True
    assert scheduler.may_credit(mode_only, observation_timestamp=60.0) is False


def test_completing_a_request_drops_its_dispatch_record() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    clock = FreshnessClock(start=50.0)
    scheduler = AcquisitionScheduler(profile=_profile([freq]), clock=clock)
    result = scheduler.ensure_fresh(
        freq, max_age=5.0, priority="user", reason="post_write_readback"
    )
    assert result.request is not None
    scheduler.record_dispatch(result.request.id, paths=(freq,), now=50.0)
    scheduler.record_acquisition_result(result.request, _changeset(at=51.0))

    assert scheduler.pending_requests() == ()
    assert scheduler.may_credit(result.request, observation_timestamp=52.0) is False


def test_fresh_dispatch_request_is_reissued_out_of_an_already_sent_request() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]))
    cadence = scheduler.ensure_fresh(
        freq, max_age=5.0, priority="background", reason="policy-cadence"
    )
    assert cadence.request is not None
    scheduler.record_dispatch(cadence.request.id, paths=(freq,), now=50.0)

    readback = scheduler.ensure_fresh(
        freq,
        max_age=5.0,
        priority="user",
        reason="post_write_readback",
        require_fresh_dispatch=True,
    )
    assert readback.request is not None

    assert readback.request.id != cadence.request.id
    assert readback.request.priority is AcquisitionPriority.USER
    assert readback.request.reasons == ("policy-cadence", "post_write_readback")
    assert scheduler.pending_requests() == (readback.request,)
    # No send has covered the reissued id, so the answer to the send at 50.0
    # cannot complete it.
    assert scheduler.may_credit(readback.request, observation_timestamp=60.0) is False


def test_fresh_dispatch_request_merges_into_a_request_no_send_covered() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]))
    cadence = scheduler.ensure_fresh(
        freq, max_age=5.0, priority="background", reason="policy-cadence"
    )
    assert cadence.request is not None

    readback = scheduler.ensure_fresh(
        freq,
        max_age=5.0,
        priority="user",
        reason="post_write_readback",
        require_fresh_dispatch=True,
    )
    assert readback.request is not None
    assert readback.request.id == cadence.request.id


def test_fresh_dispatch_reissue_is_per_path_of_the_incoming_request() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    scheduler = AcquisitionScheduler(profile=_profile([freq, mode]))
    cadence = scheduler.ensure_fresh(
        (freq, mode), max_age=5.0, priority="background", reason="policy-cadence"
    )
    assert cadence.request is not None
    scheduler.record_dispatch(cadence.request.id, paths=(freq,), now=50.0)

    # ``mode`` never went out under that id, so the pass that has yet to send
    # it is already the fresh send this caller needs.
    mode_readback = scheduler.ensure_fresh(
        mode,
        max_age=5.0,
        priority="user",
        reason="post_write_readback",
        require_fresh_dispatch=True,
    )
    assert mode_readback.request is not None
    assert mode_readback.request.id == cadence.request.id

    freq_readback = scheduler.ensure_fresh(
        freq,
        max_age=5.0,
        priority="user",
        reason="post_write_readback",
        require_fresh_dispatch=True,
    )
    assert freq_readback.request is not None
    assert freq_readback.request.id != cadence.request.id


def test_fresh_dispatch_reissue_drops_the_previous_id_dispatch_and_claim() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    scheduler = AcquisitionScheduler(profile=_profile([freq]))
    cadence = scheduler.ensure_fresh(
        freq, max_age=5.0, priority="background", reason="policy-cadence"
    )
    assert cadence.request is not None
    seat = object()
    assert (
        scheduler.try_claim(cadence.request, claimant=seat, provider_generation=0)
        is True
    )
    scheduler.record_dispatch(cadence.request.id, paths=(freq,), now=50.0)

    readback = scheduler.ensure_fresh(
        freq,
        max_age=5.0,
        priority="user",
        reason="post_write_readback",
        require_fresh_dispatch=True,
    )
    assert readback.request is not None

    assert scheduler.may_credit(cadence.request, observation_timestamp=60.0) is False
    assert (
        scheduler.claim_is_current(
            cadence.request, claimant=seat, provider_generation=0
        )
        is False
    )


def test_fresh_dispatch_reissue_carries_the_pending_cadence_update() -> None:
    policy = AcquisitionPolicy(
        cadence_seconds=1.0,
        freshness_ttl_seconds=10.0,
        adaptive_decay=AdaptiveDecayPolicy(
            enabled=True,
            idle_multiplier=2.0,
            max_cadence_seconds=8.0,
        ),
    )
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    clock = FreshnessClock(start=230.0)
    scheduler = AcquisitionScheduler(
        profile=_profile([freq, mode], default_policy=policy),
        clock=clock,
    )

    grouped = scheduler.due_requests()[0]
    scheduler.record_dispatch(grouped.id, paths=(freq,), now=clock.now())
    scheduler.record_acquisition_result(
        replace(grouped, paths=(mode,), capability_ids=(str(mode),)),
        _changeset(
            changes=(FieldChange(path=mode, previous="USB", current="LSB"),),
            at=clock.now(),
        ),
    )

    readback = scheduler.ensure_fresh(
        freq,
        max_age=5.0,
        priority="user",
        reason="post_write_readback",
        require_fresh_dispatch=True,
    )
    assert readback.request is not None
    assert readback.request.id != grouped.id

    scheduler.record_acquisition_result(readback.request, _changeset(at=clock.now()))

    # The change on ``mode`` was carried across the reissue, so the group's
    # cadence resets to its base rather than decaying by idle_multiplier.
    diagnostics = scheduler.diagnostics()
    assert diagnostics["cadenceByPath"][str(freq)]["currentCadenceSeconds"] == 1.0
    assert scheduler._pending_cadence_by_key == {}


def test_fresh_dispatch_reissue_needs_only_one_incoming_path_dispatched() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    mode = FieldPath.active("main", "freq_mode", "mode")
    scheduler = AcquisitionScheduler(profile=_profile([freq, mode]))
    cadence = scheduler.ensure_fresh(
        (freq, mode), max_age=5.0, priority="background", reason="policy-cadence"
    )
    assert cadence.request is not None
    scheduler.record_dispatch(cadence.request.id, paths=(freq,), now=50.0)

    # ``freq`` has gone out under that id and ``mode`` has not; the read-back
    # asks for both, and the sent one is enough to reissue.
    readback = scheduler.ensure_fresh(
        (freq, mode),
        max_age=5.0,
        priority="user",
        reason="post_write_readback",
        require_fresh_dispatch=True,
    )
    assert readback.request is not None
    assert readback.request.id != cadence.request.id


# --- MOR-2599: the non-selected receiver polls one class slower --------------


def _ic7610_acquisition() -> RadioAcquisitionProfile:
    acquisition = load_rig(RIGS_DIR / "ic7610.toml").to_profile().state_acquisition
    assert acquisition is not None
    return acquisition


def _ic7300_acquisition() -> RadioAcquisitionProfile:
    acquisition = load_rig(RIGS_DIR / "ic7300.toml").to_profile().state_acquisition
    assert acquisition is not None
    return acquisition


def _class_derived_paths(
    acquisition: RadioAcquisitionProfile, receiver_id: str
) -> tuple[FieldPath, ...]:
    return tuple(
        path
        for path in acquisition.pollable_paths()
        if path.receiver_id == receiver_id and path not in acquisition.field_policies
    )


def _ic7610_scheduler(
    active_value: str | None,
) -> tuple[StateStore, StateFreshnessService, AcquisitionScheduler, FreshnessClock]:
    """IC-7610 tick-wired scheduler with ``active`` stored FRESH (or absent)."""

    clock = FreshnessClock(start=100.0)
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=_ic7610_acquisition(), clock=clock)
    service = StateFreshnessService(store=store, scheduler=scheduler)
    if active_value is not None:
        store.apply(
            _observation(
                FieldPath.global_("slow_state", "active"),
                active_value,
                at=clock.now(),
            )
        )
    return store, service, scheduler, clock


def _pending_request(
    scheduler: AcquisitionScheduler, path: FieldPath
) -> AcquisitionRequest:
    """The single queued request carrying ``path`` (MOR-2599 assertions)."""

    matches = [
        request for request in scheduler.pending_requests() if path in request.paths
    ]
    assert len(matches) == 1, (
        f"{path}: expected one pending request, got {len(matches)}"
    )
    return matches[0]


def _cadence_of(scheduler: AcquisitionScheduler, path: FieldPath) -> float:
    """The group's base cadence from diagnostics — demote-aware (MOR-2599)."""

    entry = scheduler.diagnostics()["cadenceByPath"][str(path)]
    return entry["baseCadenceSeconds"]


def _answer_pending(scheduler: AcquisitionScheduler, at: float) -> None:
    """Answer every queued request, as the drain does between ticks.

    A production change of ``active`` lands seconds apart while the drain
    answers polls in well under one; completing the queue between ticks
    keeps the flip/multi-tick tests about the scheduler, not about
    stale in-flight requests.
    """

    for request in scheduler.pending_requests():
        scheduler.record_acquisition_result(request, _changeset(changes=(), at=at))


@pytest.mark.parametrize(
    ("active", "slow_receiver", "fast_receiver"),
    [("MAIN", "sub", "main"), ("SUB", "main", "sub"), (None, None, None)],
    ids=["active-main", "active-sub", "active-unknown"],
)
def test_the_non_selected_receiver_polls_one_class_slower(
    active: str | None,
    slow_receiver: str | None,
    fast_receiver: str | None,
) -> None:
    """MOR-2599: on the IC-7610, ``global.slow_state.active`` picks the slow receiver.

    active MAIN slows every class-derived ``receiver.sub.*`` path one class;
    active SUB slows ``receiver.main.*``; nothing observed slows nothing. The
    selected receiver keeps its class cadence in every case, and demotion
    never makes a path faster. The demoted TTL rides on the queued request's
    max_age — group keys stay canonical, no re-keying.
    """

    acquisition = _ic7610_acquisition()
    _store, service, scheduler, clock = _ic7610_scheduler(active)
    service.tick(now=clock.now())

    demoted_any = False
    for receiver in ("main", "sub"):
        for path in _class_derived_paths(acquisition, receiver):
            undemoted = acquisition.policy_for(path)
            expected = (
                acquisition.policy_for(path, observed_active=active)
                if receiver == slow_receiver
                else undemoted
            )
            assert expected.cadence_seconds is not None
            assert _cadence_of(scheduler, path) == pytest.approx(
                expected.cadence_seconds
            ), path
            request = _pending_request(scheduler, path)
            if expected.freshness_ttl_seconds is None:
                # MOR-2615: a class-derived SETTING/MENU path stamps no TTL;
                # the queued request still carries a finite deadline from
                # its demoted cadence so the drain can time out a lost
                # answer.
                assert expected.cadence_seconds is not None
                assert request.max_age == pytest.approx(_cadence_of(scheduler, path)), (
                    path,
                    "a TTL-less demoted path keeps its demoted-cadence deadline",
                )
            else:
                assert request.max_age == pytest.approx(
                    expected.freshness_ttl_seconds
                ), (
                    path,
                    "the demoted TTL rides on the queued request",
                )
            assert undemoted.cadence_seconds is not None
            undemoted_cadence: float = undemoted.cadence_seconds
            assert request.policy.cadence_seconds is not None
            assert request.policy.cadence_seconds <= undemoted_cadence + 1e-9, (
                path,
                "demotion must never make a path faster",
            )
            demoted_any = demoted_any or (
                receiver == slow_receiver
                and expected.cadence_seconds != undemoted_cadence
            )
    if slow_receiver is not None:
        assert demoted_any, (
            "the IC-7610 has class-derived paths that actually demote one class"
        )


def test_the_demoted_paths_keep_the_demoted_class_ttl() -> None:
    """MOR-2599 TTL rule: a demoted path's TTL follows its demoted class.

    Every class-derived path on the non-selected receiver carries the
    demoted class's TTL on its queued request's max_age (never below twice
    the cadence it polls at), so it cannot age to stale between polls.
    MOR-2615: SETTING demotes to MENU and both carry no TTL — those paths
    stamp ``None`` and keep a cadence-derived request deadline instead.
    """

    acquisition = _ic7610_acquisition()
    _store, service, scheduler, clock = _ic7610_scheduler("MAIN")
    service.tick(now=clock.now())

    slowed = _class_derived_paths(acquisition, "sub")
    assert slowed
    seen_ttl_less = False
    for path in slowed:
        policy = acquisition.policy_for(path, observed_active="MAIN")
        assert policy.cadence_seconds is not None
        request = _pending_request(scheduler, path)
        if policy.freshness_ttl_seconds is None:
            seen_ttl_less = True
            assert request.max_age == pytest.approx(_cadence_of(scheduler, path)), path
            continue
        assert policy.freshness_ttl_seconds >= 2.0 * policy.cadence_seconds
        assert (
            policy.freshness_ttl_seconds
            > acquisition.policy_for(path).freshness_ttl_seconds
        )
        assert request.max_age == pytest.approx(policy.freshness_ttl_seconds)
    assert seen_ttl_less, "the IC-7610 has demoted SETTING paths with no TTL"


def test_explicit_profile_overrides_keep_their_cadence_when_demoted() -> None:
    """MOR-2599 scope: only class-derived paths demote.

    The IC-7610's explicit S-meter override (the reasoned 0.3 s / 2.0 s TTL
    pin) sits on the SELECTED receiver when active is MAIN and keeps its
    declared request cadence and envelope TTL: demotion never touches a
    field_policies entry.
    """

    acquisition = _ic7610_acquisition()
    s_meter = FieldPath.parse("receiver.main.meters.s_meter")
    override = acquisition.field_policies[s_meter]
    assert override.cadence_seconds is not None

    _store, service, scheduler, clock = _ic7610_scheduler("MAIN")
    service.tick(now=clock.now())

    request = _pending_request(scheduler, s_meter)
    assert request.policy.cadence_seconds == pytest.approx(override.cadence_seconds)
    assert request.policy.freshness_ttl_seconds == pytest.approx(
        override.freshness_ttl_seconds
    )


def test_a_profile_without_active_is_unchanged() -> None:
    """MOR-2599 scope: a radio that never declares ``active`` cannot demote.

    The IC-7300 polls no ``global.slow_state.active``, so the same tick —
    same caller, same keyword — leaves every path at its undemoted class
    cadence and TTL (request max_age too).
    """

    acquisition = _ic7300_acquisition()
    clock = FreshnessClock(start=100.0)
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=acquisition, clock=clock)
    service = StateFreshnessService(store=store, scheduler=scheduler)
    service.tick(now=clock.now())
    for path in acquisition.pollable_paths():
        expected = acquisition.policy_for(path)
        assert expected.cadence_seconds is not None
        if expected.tx_only:
            # TX-only groups are gated off the receive tick (MOR-1485).
            continue
        request = _pending_request(scheduler, path)
        assert request.policy.cadence_seconds == pytest.approx(
            expected.cadence_seconds
        ), path
        assert request.policy.freshness_ttl_seconds == pytest.approx(
            expected.freshness_ttl_seconds
        ), path


def test_a_live_switch_of_active_flips_which_receiver_is_slow() -> None:
    """MOR-2599: a change of ``active`` takes effect on the next tick.

    No reconnect: after the store's ``active`` observation flips MAIN -> SUB,
    the very next due-request computation polls receiver.main's class-derived
    paths at the demoted cadence and returns receiver.sub's to their class
    cadence. Group keys are canonical, so no request pile-up happens.
    """

    acquisition = _ic7610_acquisition()
    store, service, scheduler, clock = _ic7610_scheduler("MAIN")
    service.tick(now=clock.now())

    sub_path = FieldPath.parse("receiver.sub.operator_controls.af_level")
    main_path = FieldPath.parse("receiver.main.operator_controls.af_level")
    undemoted = acquisition.policy_for(sub_path)
    demoted = acquisition.policy_for(main_path, observed_active="SUB")
    assert demoted.freshness_ttl_seconds is not None
    assert _cadence_of(scheduler, sub_path) == pytest.approx(5.0)  # control -> panel
    assert _cadence_of(scheduler, main_path) == pytest.approx(2.0)

    _answer_pending(scheduler, at=clock.now())
    store.apply(
        _observation(FieldPath.global_("slow_state", "active"), "SUB", at=clock.now())
    )
    clock.advance(2.0)
    service.tick(now=clock.now())

    assert _cadence_of(scheduler, sub_path) == pytest.approx(undemoted.cadence_seconds)
    assert _cadence_of(scheduler, main_path) == pytest.approx(demoted.cadence_seconds)
    sub_request = _pending_request(scheduler, sub_path)
    main_request = _pending_request(scheduler, main_path)
    assert undemoted.freshness_ttl_seconds is not None
    assert demoted.freshness_ttl_seconds is not None
    assert sub_request.max_age == pytest.approx(undemoted.freshness_ttl_seconds)
    assert main_request.max_age == pytest.approx(demoted.freshness_ttl_seconds)


# --- PR #3643 round 2: cadence clock/dedupe and demoted TTL stamping ---------


def test_the_demoted_receiver_polls_at_the_demoted_cadence_over_many_ticks() -> None:
    """PR #3643 finding 1: many ticks with answered polls, constant active=MAIN.

    Demotion re-keys the group map BEFORE due-ness is judged, so the demoted
    group's cadence clock and the pending-request dedupe follow the key the
    request is queued under. The non-selected receiver is polled at its
    demoted cadence — LESS often than the selected twin, and never faster
    than its undemoted cadence — not at the tick rate.
    """

    acquisition = _ic7610_acquisition()
    _store, service, scheduler, clock = _ic7610_scheduler("MAIN")
    sub_path = FieldPath.parse("receiver.sub.active.freq_mode.freq_hz")
    main_path = FieldPath.parse("receiver.main.active.freq_mode.freq_hz")
    undemoted_sub = acquisition.policy_for(sub_path)
    demoted_sub = acquisition.policy_for(sub_path, observed_active="MAIN")
    assert undemoted_sub.cadence_seconds is not None
    assert demoted_sub.cadence_seconds is not None

    step, seconds = 0.1, 20.0
    at = clock.now()
    counts: dict[FieldPath, int] = {sub_path: 0, main_path: 0}
    for _ in range(int(seconds / step)):
        service.tick(now=at)
        for request in scheduler.pending_requests():
            for path in (sub_path, main_path):
                if path in request.paths:
                    counts[path] += 1
            scheduler.record_acquisition_result(request, _changeset(changes=(), at=at))
        at += step

    assert counts[main_path] > counts[sub_path] > 0
    demoted_max = int(seconds / demoted_sub.cadence_seconds) + 2
    undemoted_max = int(seconds / undemoted_sub.cadence_seconds) + 2
    assert counts[sub_path] <= demoted_max, (
        "the demoted receiver must not poll faster than its demoted cadence"
    )
    assert counts[sub_path] < undemoted_max, (
        "the demoted receiver must poll less often than its undemoted cadence"
    )


def test_an_observation_of_a_demoted_path_carries_the_demoted_ttl_until_the_next_poll() -> (
    None
):
    """PR #3643 finding 2: a poll answer stamps the demoted class's TTL.

    The provider-adapter seam resolves ``policy_for(path, observed_active)``
    at stamping time; the observation's ``max_age`` is at least 2x the
    demoted cadence, so the path stays FRESH until the next demoted poll
    lands (and never goes stale between polls).
    """

    acquisition = _ic7610_acquisition()
    sub_path = FieldPath.parse("receiver.sub.active.freq_mode.freq_hz")
    demoted = acquisition.policy_for(sub_path, observed_active="MAIN")
    undemoted = acquisition.policy_for(sub_path)
    assert demoted.cadence_seconds is not None
    assert demoted.freshness_ttl_seconds is not None
    adapter = ProviderObservationAdapter(
        profile=acquisition,
        source="poll_response",
        observed_active_getter=lambda: "MAIN",
    )
    observation = adapter.observation(sub_path, 7_140_500.0, timestamp_monotonic=100.0)
    clock = FreshnessClock(start=100.0)
    store = StateStore(freshness_clock=clock)

    assert observation.max_age == pytest.approx(demoted.freshness_ttl_seconds)
    assert undemoted.freshness_ttl_seconds is not None
    assert observation.max_age > undemoted.freshness_ttl_seconds
    assert observation.max_age >= 2.0 * demoted.cadence_seconds
    store.apply(observation)
    assert store.snapshot().field(sub_path).freshness is FreshnessState.FRESH
    for now in (101.0, 101.9):
        store.mark_stale_due(now=now)
        assert store.snapshot().field(sub_path).freshness is FreshnessState.FRESH, (
            "must stay FRESH until the next demoted poll lands"
        )


def test_freshness_tick_treats_a_true_tx_hint_as_transmit_without_observed_ptt() -> (
    None
):
    """MOR-2616: a managed-key hint makes TX_METER groups due before PTT is observed.

    Observed PTT is absent. The hint is true, so the next tick queues the
    tx_only group. The hint then returns false and a fresh tick queues nothing.
    """

    clock = FreshnessClock(start=720.0)
    swr = FieldPath.global_("meters", "swr")
    alc = FieldPath.global_("meters", "alc")
    profile = _profile([swr, alc])
    hint = {"keyed": True}

    def tx_active_hint() -> bool:
        return hint["keyed"]

    keyed_store = StateStore(freshness_clock=clock)
    keyed_scheduler = AcquisitionScheduler(profile=profile, clock=clock)
    keyed_service = StateFreshnessService(
        store=keyed_store,
        scheduler=keyed_scheduler,
        interval_seconds=1.0,
        tx_active_hint=tx_active_hint,
    )
    keyed_service.tick(now=clock.now())
    keyed = [
        request
        for request in keyed_scheduler.pending_requests()
        if swr in request.paths or alc in request.paths
    ]
    assert keyed, "TX_METER group must be due while the hint is keyed"
    assert all(request.policy.tx_only for request in keyed)

    hint["keyed"] = False
    released_store = StateStore(freshness_clock=clock)
    released_scheduler = AcquisitionScheduler(profile=profile, clock=clock)
    released_service = StateFreshnessService(
        store=released_store,
        scheduler=released_scheduler,
        interval_seconds=1.0,
        tx_active_hint=tx_active_hint,
    )
    released_service.tick(now=clock.now())
    assert released_scheduler.pending_requests() == ()


def test_freshness_tick_treats_a_raising_tx_hint_as_false(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hint that raises must not open the TX gate, and is logged at debug."""

    clock = FreshnessClock(start=710.0)
    swr = FieldPath.global_("meters", "swr")
    store = StateStore(freshness_clock=clock)
    scheduler = AcquisitionScheduler(profile=_profile([swr]), clock=clock)

    def tx_active_hint() -> bool:
        raise RuntimeError("hint unavailable")

    service = StateFreshnessService(
        store=store,
        scheduler=scheduler,
        interval_seconds=1.0,
        tx_active_hint=tx_active_hint,
    )

    with caplog.at_level(logging.DEBUG, logger="rigplane.core.acquisition_scheduler"):
        service.tick(now=clock.now())

    assert scheduler.pending_requests() == ()
    assert any("tx_active_hint" in record.message for record in caplog.records)


def test_tx_active_helper_pins_store_hint_and_failure_cases() -> None:
    """MOR-2638: one ``tx_active`` body for the drain and the freshness service.

    Store PTT alone opens the gate; a true hint opens it when the store has
    not confirmed; a raising hint is False; a None hint leaves the store's
    answer (including the drain's no-store-yet case).
    """

    clock = FreshnessClock(start=100.0)
    ptt = FieldPath.global_("tx_state", "ptt")
    keyed = StateStore(freshness_clock=clock)
    keyed.apply(_observation(ptt, True, at=100.0, max_age=1000.0))
    idle = StateStore(freshness_clock=clock)

    def raising() -> bool:
        raise RuntimeError("hint unavailable")

    # the store says TX
    assert tx_active(keyed, lambda: False) is True
    assert tx_active(keyed, raising) is True
    # the hint says TX
    assert tx_active(idle, lambda: True) is True
    # the hint raises -> False
    assert tx_active(idle, raising) is False
    # a None hint -> the store's answer
    assert tx_active(keyed, None) is True
    assert tx_active(idle, None) is False
    assert tx_active(None, None) is False
    assert tx_active(None, lambda: True) is True


def test_civ_rx_stamps_the_demoted_ttl_on_poll_responses() -> None:
    """PR #3643 finding 2: the CI-V poll-response TTL site demotes.

    ``runtime/_civ_rx._observation_max_age`` resolves the demoted class's
    TTL for the non-selected receiver when the caller passes the observed
    ``active`` value (the web seat derives it from the same store the
    freshness tick reads).
    """

    profile = load_rig(RIGS_DIR / "ic7610.toml").to_profile()
    sub_path = FieldPath.parse("receiver.sub.active.freq_mode.freq_hz")
    acquisition = profile.state_acquisition
    assert acquisition is not None
    demoted = acquisition.policy_for(sub_path, observed_active="MAIN")
    undemoted = acquisition.policy_for(sub_path)
    assert demoted.cadence_seconds is not None
    assert demoted.freshness_ttl_seconds is not None

    stamped = _civ_rx._observation_max_age(  # noqa: SLF001
        profile, sub_path, observed_active="MAIN"
    )
    assert stamped == pytest.approx(demoted.freshness_ttl_seconds)
    assert undemoted.freshness_ttl_seconds is not None
    assert stamped > undemoted.freshness_ttl_seconds
    assert stamped >= 2.0 * demoted.cadence_seconds

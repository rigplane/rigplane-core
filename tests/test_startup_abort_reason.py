"""Start-up aborts carry a typed reason code (MOR-4972).

Each test drives the real producer — never a hand-written message — and
asserts the code it emits, the ``[reason=<code>]`` token in the abort
text, and the round-trip through :func:`parse_startup_abort_reason`.
``test_gate_refused_critical_path_aborts_with_refused_code`` hands the
code in: it pins the refused wording of
``_record_critical_startup_defect`` given
``reason_code=DECLARED_READ_REFUSED``, while the gate-level twin in
``tests/test_startup_state_gate.py``
(``test_refused_critical_path_fails_startup_as_refused_after_three_attempts``)
drives the real gate choice that selects that code.
"""

from __future__ import annotations

import errno
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from rigplane.backends.rigctld_client.observations import (
    RigctldClientObservationAdapter,
)
from rigplane.backends.yaesu_cat.observations import YaesuObservationAdapter
from rigplane.backends.yaesu_cat.parser import CatParseError
from rigplane.backends.yaesu_cat.radio import CatReadParseError
from rigplane.backends.yaesu_cat.transport import (
    CatCommandRejected,
    CatTimeoutError,
)
from rigplane.core.acquisition_scheduler import (
    AcquisitionScheduler,
    DeclaredCommandDefect,
    DeclaredReadFailure,
)
from rigplane.core.serial_open import SerialOpenOsError
from rigplane.core.state_acquisition_policy import (
    AcquisitionPolicy,
    FieldCapability,
    RadioAcquisitionProfile,
)
from rigplane.core.state_pipeline_contracts import ChangeSet, FieldPath
from rigplane.exceptions import TimeoutError as RadioTimeoutError
from rigplane.runtime.startup_checks import (
    assert_radio_startup_ready,
    wait_for_radio_startup_ready,
)
from rigplane.startup_abort import (
    StartupAbortReason,
    parse_startup_abort_reason,
    parse_startup_os_error,
    startup_os_error_token,
)
from rigplane.web.web_startup import (
    _abort_on_startup_defect,
    _record_critical_startup_defect,
)

FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
MODE = FieldPath.active("main", "freq_mode", "mode")
SPLIT = FieldPath.global_("tx_state", "split")

_REFUSING = "Refusing to start a half-working server."


def test_startup_exit_fields_round_trip_and_ignore_extensions() -> None:
    from rigplane.startup_abort import StartupCriticalReadFailure, StartupExitEvent

    failure = StartupCriticalReadFailure(
        path=str(FREQ),
        command="25 00",
        outcome="unanswered",
        attempts=5,
        elapsed_seconds=16.25,
    )
    event = StartupExitEvent(critical_read=failure, message="Required read unanswered.")
    payload = json.loads(event.to_json())
    payload["future_field"] = {"ignored": True}
    payload["critical_read"]["future_evidence"] = "ignored"
    assert StartupExitEvent.from_json(json.dumps(payload)) == event


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("outcome", "busy"),
        ("attempts", True),
        ("attempts", 0),
        ("elapsed_seconds", -1),
        ("elapsed_seconds", float("nan")),
        ("elapsed_seconds", float("inf")),
        ("elapsed_seconds", "3"),
        ("path", None),
        ("command", []),
    ],
)
def test_startup_exit_parser_rejects_invalid_known_fields(field, value) -> None:
    from rigplane.startup_abort import StartupCriticalReadFailure, StartupExitEvent

    event = StartupExitEvent(
        critical_read=StartupCriticalReadFailure(str(FREQ), "25 00", "refused", 3, 1.0),
        message="Required read refused.",
    )
    payload = json.loads(event.to_json())
    payload["critical_read"][field] = value
    assert StartupExitEvent.from_json(json.dumps(payload)) is None


@pytest.mark.parametrize(
    "error",
    [
        SerialOpenOsError("win32", 5, "ERROR_ACCESS_DENIED"),
        SerialOpenOsError("win32", 87, None),
        SerialOpenOsError("posix", errno.EBUSY, "EBUSY"),
    ],
)
def test_startup_os_error_token_round_trips(error: SerialOpenOsError) -> None:
    detail = "Error: Failed to open serial port" + startup_os_error_token(error)
    assert parse_startup_os_error(detail) == error


@pytest.mark.parametrize(
    "token",
    ["", " [os_error=other:5]", " [os_error=win32:five]", " [os_error=win32:5"],
)
def test_startup_os_error_parser_tolerates_old_or_invalid_details(token: str) -> None:
    assert parse_startup_os_error("Error: Failed to open serial port" + token) is None


def _profile(paths: tuple[FieldPath, ...]) -> RadioAcquisitionProfile:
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
        default_policy=AcquisitionPolicy(),
        field_policies={},
    )


def _scheduler(paths: tuple[FieldPath, ...] = (FREQ, MODE)) -> AcquisitionScheduler:
    return AcquisitionScheduler(profile=_profile(paths))


def _abort_text(scheduler: AcquisitionScheduler) -> str:
    with pytest.raises(RuntimeError) as caught:
        _abort_on_startup_defect(scheduler)
    return str(caught.value)


def test_gate_records_unanswered_code_and_abort_carries_token() -> None:
    """The real gate producer labels the unanswered critical path."""

    scheduler = _scheduler()
    server = SimpleNamespace(_radio=SimpleNamespace(_profile=None))
    _record_critical_startup_defect(
        server, scheduler, FREQ, attempts=5, elapsed_seconds=16.25
    )

    defect = scheduler.startup_defect
    assert defect is not None
    assert defect.reason_code is StartupAbortReason.CRITICAL_PATH_UNANSWERED
    assert defect.critical_read is not None
    assert defect.critical_read.path == str(FREQ)
    assert defect.critical_read.outcome == "unanswered"
    assert defect.critical_read.attempts == 5
    assert defect.critical_read.elapsed_seconds == 16.25

    from rigplane.startup_abort import StartupAborted

    with pytest.raises(StartupAborted) as caught:
        _abort_on_startup_defect(scheduler)
    assert caught.value.critical_read is defect.critical_read

    message = _abort_text(scheduler)
    assert message.startswith("web startup aborted: ")
    assert "still unanswered after 5 read attempts" in message
    assert f"the radio did not answer {FREQ}" in message
    assert "[reason=critical_path_unanswered]" in message
    assert message.index("[reason=") < message.index(_REFUSING)
    assert message.endswith(_REFUSING)
    assert parse_startup_abort_reason(message) is (
        StartupAbortReason.CRITICAL_PATH_UNANSWERED
    )


def test_gate_refused_critical_path_aborts_with_refused_code() -> None:
    """Three refusals on a critical path abort as refused, not unanswered."""

    scheduler = _scheduler()
    server = SimpleNamespace(_radio=SimpleNamespace(_profile=None))
    for now in (10.0, 11.0, 12.0):
        scheduler.record_read_refusal((FREQ,), now=now)
    assert scheduler.consecutive_refusals(FREQ) == 3

    _record_critical_startup_defect(
        server, scheduler, FREQ, reason_code=StartupAbortReason.DECLARED_READ_REFUSED
    )

    defect = scheduler.startup_defect
    assert defect is not None
    assert defect.reason_code is StartupAbortReason.DECLARED_READ_REFUSED

    message = _abort_text(scheduler)
    assert "read refused after 3 failed reads of its request group" in message
    assert "still unanswered" not in message
    assert "[reason=declared_read_refused]" in message
    assert message.index("[reason=") < message.index(_REFUSING)
    assert message.endswith(_REFUSING)
    assert parse_startup_abort_reason(message) is (
        StartupAbortReason.DECLARED_READ_REFUSED
    )


@pytest.mark.parametrize("initial", [0, 1])
def test_shared_startup_retry_stops_at_two_extra_attempts(initial: int) -> None:
    scheduler = _scheduler()
    scheduler.begin_startup_read_retry(initial_budget=3, initial=initial)
    assert not scheduler.startup_read_retry_exhausted(
        FREQ, attempts=2, initial_budget=3, now=1.0
    )
    assert not scheduler.startup_read_retry_pending(FREQ)
    for attempts in (3, 4):
        assert not scheduler.startup_read_retry_exhausted(
            FREQ, attempts=attempts, initial_budget=3, now=float(attempts)
        )
    assert scheduler.startup_read_retry_exhausted(
        FREQ, attempts=5, initial_budget=3, now=5.0
    )
    scheduler.end_startup_read_retry()
    assert not scheduler.startup_read_retry_pending(FREQ)


def test_shared_startup_retry_time_cap_wins_and_counts_inflight_read() -> None:
    scheduler = _scheduler()
    scheduler.begin_startup_read_retry(initial_budget=3, initial=1)
    assert not scheduler.startup_read_retry_exhausted(
        FREQ, attempts=3, initial_budget=3, now=20.0
    )
    assert not scheduler.startup_read_retry_exhausted(
        FREQ, attempts=4, initial_budget=3, now=29.99
    )
    assert scheduler.startup_read_retry_wait(now=29.99, gap=0.05) == pytest.approx(0.01)
    for read in range(4):
        scheduler.record_dispatch(str(read), paths=(FREQ,), now=21.0 + read)
    assert scheduler.declared_read_deferred((FREQ,), now=25.0)
    assert scheduler.startup_read_retry_exhausted(
        FREQ, attempts=4, initial_budget=3, now=30.0
    )
    assert scheduler.startup_read_retry_exhausted(
        FREQ, attempts=0, initial_budget=3, now=30.0
    )
    assert scheduler.startup_read_total_attempts(FREQ, failed=4) == 5
    assert scheduler.declared_read_deferred((FREQ,), now=30.0)
    scheduler.end_startup_read_retry()
    assert not scheduler.declared_read_deferred((FREQ,), now=30.0)


def test_startup_retry_last_sent_read_keeps_its_answer_window() -> None:
    scheduler = _scheduler()
    scheduler.begin_startup_read_retry(initial_budget=3, initial=1)
    scheduler.startup_read_retry_exhausted(FREQ, attempts=3, initial_budget=3, now=0.0)
    for read in range(4):
        scheduler.ensure_fresh(
            (FREQ,), max_age=1e-9, priority="background", reason="startup-gate"
        )
        (request,) = scheduler.pending_requests()
        scheduler.record_dispatch(request.id, paths=(FREQ,), now=float(read))
        # The gate clock is independent of the scheduler's real clock here.
        assert scheduler.dispatchable_requests() == (request,)
        scheduler.record_acquisition_failure(
            request,
            reason="acquisition_request_timeout",
            failed_paths=(FREQ,),
            now=float(read),
            link_healthy=False,
        )
    assert scheduler.startup_read_failed_attempts(FREQ, initial=1) == 5
    assert scheduler.declared_read_deferred((FREQ,), now=4.0)
    scheduler.ensure_fresh(
        (FREQ,), max_age=1e-9, priority="background", reason="startup-gate"
    )
    assert scheduler.pending_requests() == ()
    scheduler.end_startup_read_retry()


def test_startup_retry_counts_timeouts_even_when_a_sibling_answers() -> None:
    scheduler = AcquisitionScheduler(
        profile=replace(
            _profile((FREQ, MODE)),
            default_policy=AcquisitionPolicy(cadence_seconds=1.0),
        )
    )
    scheduler.begin_startup_read_retry(initial_budget=3, initial=1)
    for read in range(4):
        scheduler.ensure_fresh(
            (FREQ, MODE), max_age=1e-9, priority="background", reason="startup-gate"
        )
        (request,) = scheduler.pending_requests()
        scheduler.record_dispatch(request.id, paths=(FREQ, MODE), now=float(read))
        scheduler.record_acquisition_result(
            replace(request, paths=(MODE,)),
            ChangeSet(
                revision=read,
                freshness_revision=read,
                observation_seq=read,
                changes=(),
                timestamp_monotonic=float(read),
                sources=(),
            ),
        )
        scheduler.record_acquisition_failure(
            request,
            reason="acquisition_request_timeout",
            failed_paths=(FREQ,),
            now=float(read),
            link_healthy=False,
        )
        assert scheduler.consecutive_request_timeouts(FREQ) == 1
        attempts = read + 2  # initial fetch plus the real terminal timeouts
        assert scheduler.startup_read_failed_attempts(FREQ, initial=1) == attempts
        assert scheduler.startup_read_retry_exhausted(
            FREQ, attempts=attempts, initial_budget=3, now=float(read)
        ) is (attempts == 5)
    scheduler.end_startup_read_retry()


@pytest.mark.parametrize("failure", ["refused", "malformed"])
def test_shared_startup_retry_defers_lane_timeout_defects_only(
    failure: DeclaredReadFailure,
) -> None:
    scheduler = _scheduler()
    scheduler.begin_startup_read_retry(initial_budget=3, initial=0)
    for attempts in (3, 4, 5):
        scheduler.record_declared_read_failure(
            DeclaredCommandDefect(
                label="frequency",
                paths=(FREQ,),
                command="FA;",
                frame="",
                detail="timeout",
            ),
            reason="timeout",
            now=float(attempts),
        )
        assert scheduler.startup_defect is None
        assert scheduler.startup_read_failed_attempts(FREQ, initial=0) == attempts
        assert scheduler.startup_read_retry_exhausted(
            FREQ, attempts=attempts, initial_budget=3, now=float(attempts)
        ) is (attempts == 5)
    scheduler.record_declared_read_failure(
        DeclaredCommandDefect(
            label="frequency",
            paths=(FREQ,),
            command="FA;",
            frame="?;",
            detail="refused",
        ),
        reason=failure,
        now=6.0,
    )
    assert scheduler.startup_defect is not None
    assert scheduler.startup_defect.reason_code is (
        StartupAbortReason.DECLARED_READ_REFUSED
        if failure == "refused"
        else StartupAbortReason.DECLARED_READ_MALFORMED
    )
    scheduler.end_startup_read_retry()


def test_answer_clears_shared_retry_deadline() -> None:
    scheduler = _scheduler()
    scheduler.begin_startup_read_retry(initial_budget=3, initial=0)
    scheduler.startup_read_retry_exhausted(FREQ, attempts=3, initial_budget=3, now=0.0)
    scheduler.end_refusals((FREQ,))
    assert scheduler.startup_read_answered(FREQ, observed_at=1.0)
    assert not scheduler.startup_read_retry_pending(FREQ)
    assert scheduler.startup_read_retry_wait(now=20.0, gap=0.05) == 0.05
    scheduler.end_startup_read_retry()


def test_another_critical_path_does_not_restart_the_extra_time_cap() -> None:
    scheduler = _scheduler()
    scheduler.begin_startup_read_retry(initial_budget=3, initial=0)
    assert not scheduler.startup_read_retry_exhausted(
        FREQ, attempts=3, initial_budget=3, now=0.0
    )
    scheduler.end_refusals((FREQ,))
    assert not scheduler.startup_read_retry_exhausted(
        MODE, attempts=3, initial_budget=3, now=9.0
    )
    assert scheduler.startup_read_retry_exhausted(
        MODE, attempts=3, initial_budget=3, now=10.0
    )
    scheduler.end_startup_read_retry()


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("refused", StartupAbortReason.DECLARED_READ_REFUSED),
        ("malformed", StartupAbortReason.DECLARED_READ_MALFORMED),
        ("timeout", StartupAbortReason.DECLARED_READ_TIMEOUT),
    ],
)
def test_declared_failure_maps_typed_reason_to_code(
    reason: DeclaredReadFailure, code: StartupAbortReason
) -> None:
    """The real scheduler maps each typed failure to its abort code."""

    scheduler = _scheduler()
    scheduler.record_declared_read_failure(
        DeclaredCommandDefect(
            label="main.mode",
            paths=(MODE,),
            command="MD0;",
            frame="?;",
            detail="boom",
        ),
        reason=reason,
        now=10.0,
    )

    defect = scheduler.startup_defect
    assert defect is not None
    assert defect.reason_code is code
    message = _abort_text(scheduler)
    assert f"[reason={code.value}]" in message
    assert message.endswith(_REFUSING)
    assert parse_startup_abort_reason(message) is code


def test_declared_failure_narrows_to_critical_paths_and_keeps_code() -> None:
    """A mixed defect still aborts with the code, narrowed to critical."""

    scheduler = _scheduler((FREQ, SPLIT))
    scheduler.record_declared_read_failure(
        DeclaredCommandDefect(
            label="mixed",
            paths=(FREQ, SPLIT),
            command="MD0;",
            frame="?;",
            detail="boom",
        ),
        reason="refused",
        now=10.0,
    )

    defect = scheduler.startup_defect
    assert defect is not None
    assert defect.paths == (FREQ,)
    assert defect.reason_code is StartupAbortReason.DECLARED_READ_REFUSED
    assert parse_startup_abort_reason(_abort_text(scheduler)) is (
        StartupAbortReason.DECLARED_READ_REFUSED
    )


def test_yaesu_refused_producer_emits_refused_code() -> None:
    """A real refused CAT read ends in the refused abort code."""

    scheduler = _scheduler()
    adapter = YaesuObservationAdapter(
        SimpleNamespace(_acquisition_scheduler=scheduler),
        profile=_profile((MODE,)),
        clock=lambda: 10.0,
    )
    assert (
        adapter._record_declared_failure(
            "main.mode", CatCommandRejected("rej", command="MD0;"), (MODE,)
        )
        is True
    )

    defect = scheduler.startup_defect
    assert defect is not None
    assert defect.reason_code is StartupAbortReason.DECLARED_READ_REFUSED
    assert defect.command == "MD0;"
    assert defect.frame == "?;"
    assert parse_startup_abort_reason(_abort_text(scheduler)) is (
        StartupAbortReason.DECLARED_READ_REFUSED
    )


def test_yaesu_malformed_producer_emits_malformed_code() -> None:
    """A real unparseable CAT reply ends in the malformed abort code."""

    scheduler = _scheduler()
    adapter = YaesuObservationAdapter(
        SimpleNamespace(_acquisition_scheduler=scheduler),
        profile=_profile((MODE,)),
        clock=lambda: 10.0,
    )
    parse_error = CatParseError("MD0;", "??;", "bad reply")
    assert (
        adapter._record_declared_failure(
            "main.mode", CatReadParseError("MD0;", parse_error), (MODE,)
        )
        is True
    )

    assert scheduler.startup_defect is not None
    assert scheduler.startup_defect.reason_code is (
        StartupAbortReason.DECLARED_READ_MALFORMED
    )
    assert parse_startup_abort_reason(_abort_text(scheduler)) is (
        StartupAbortReason.DECLARED_READ_MALFORMED
    )


def test_yaesu_timeout_producer_emits_timeout_code() -> None:
    """A real unanswered CAT read ends in the timeout abort code."""

    scheduler = _scheduler()
    adapter = YaesuObservationAdapter(
        SimpleNamespace(_acquisition_scheduler=scheduler),
        profile=_profile((MODE,)),
        clock=lambda: 10.0,
    )
    assert (
        adapter._record_declared_failure(
            "main.mode", CatTimeoutError("no answer", command="MD0;"), (MODE,)
        )
        is True
    )

    assert scheduler.startup_defect is not None
    assert scheduler.startup_defect.reason_code is (
        StartupAbortReason.DECLARED_READ_TIMEOUT
    )
    assert parse_startup_abort_reason(_abort_text(scheduler)) is (
        StartupAbortReason.DECLARED_READ_TIMEOUT
    )


def test_rigctld_unanswered_producer_emits_timeout_code() -> None:
    """Three real unanswered rigctld reads record the timeout code."""

    scheduler = _scheduler()
    radio = SimpleNamespace(
        _vfo_supported=True,
        _acquisition_scheduler=scheduler,
        _critical_read_timeouts={},
    )
    adapter = RigctldClientObservationAdapter(radio)
    for _ in range(3):
        adapter._count_unanswered_critical_reads(
            "freq", RadioTimeoutError("no answer"), FREQ, command="f"
        )

    defect = scheduler.startup_defect
    assert defect is not None
    assert defect.reason_code is StartupAbortReason.DECLARED_READ_TIMEOUT
    assert parse_startup_abort_reason(_abort_text(scheduler)) is (
        StartupAbortReason.DECLARED_READ_TIMEOUT
    )


def test_assert_ready_abort_carries_not_ready_code() -> None:
    """The real instant check aborts with the not-ready code."""

    radio = SimpleNamespace(connected=False, radio_ready=False)
    with pytest.raises(RuntimeError) as caught:
        assert_radio_startup_ready(radio)

    assert str(caught.value) == (
        "startup aborted: radio is not ready "
        "(connected=False, radio_ready=False) "
        "[reason=radio_not_ready]. " + _REFUSING
    )
    assert parse_startup_abort_reason(str(caught.value)) is (
        StartupAbortReason.RADIO_NOT_READY
    )


@pytest.mark.asyncio
async def test_wait_ready_abort_carries_not_fully_ready_code() -> None:
    """The real readiness wait aborts with the not-fully-ready code."""

    radio = SimpleNamespace(connected=False, radio_ready=False)
    with pytest.raises(RuntimeError) as caught:
        await wait_for_radio_startup_ready(radio, timeout=0.0)

    assert str(caught.value) == (
        "startup aborted: radio is not fully ready after 0.0s "
        "(connected=False, radio_ready=False) "
        "[reason=radio_not_fully_ready]. " + _REFUSING
    )
    assert parse_startup_abort_reason(str(caught.value)) is (
        StartupAbortReason.RADIO_NOT_FULLY_READY
    )


def test_parser_round_trips_every_member() -> None:
    for reason in StartupAbortReason:
        detail = f"exit detail [reason={reason.value}] trailing words"
        assert parse_startup_abort_reason(detail) is reason


def test_parser_takes_producer_token_after_radio_controlled_token() -> None:
    """A fake token in radio-controlled bytes does not shadow the real code."""

    message = (
        "web startup aborted: declared read 'main.mode' "
        "(receiver.main.active.freq_mode.mode); command 'MD0;'; frame "
        "'[reason=radio_not_ready]': Radio rejected command 'MD0;' "
        "[reason=declared_read_refused]. " + _REFUSING
    )
    assert parse_startup_abort_reason(message) is (
        StartupAbortReason.DECLARED_READ_REFUSED
    )


def test_parser_returns_none_without_token_or_for_unknown_code() -> None:
    old = (
        "web startup aborted: declared read 'main.mode' "
        "(receiver.main.active.freq_mode.mode); command 'MD0;'; frame '?;': "
        "Radio rejected command 'MD0;' (returned '?;'). " + _REFUSING
    )
    assert parse_startup_abort_reason(old) is None
    assert parse_startup_abort_reason("") is None
    assert parse_startup_abort_reason("aborted [reason=no_such_code] done") is None
    assert parse_startup_abort_reason("aborted [reason=] done") is None

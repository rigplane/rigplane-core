"""Hardware-execution path for the ``rigplane validate`` vertical.

Given an *already-connected* :class:`~rigplane.core.radio_protocol.Radio`,
execute the planned checks in a :class:`MatrixTemplate` against the live
radio and return per-level :class:`LevelResult` evidence.

Safety posture (read/write by default, with automatic restore):

* RX-safe write checks default to a read-modify-verify-restore (RMVR) cycle:
  read the original value, write a different value, verify the readback, then
  always restore the original in a ``finally`` block that never raises.
* When ``allow_writes`` is ``False`` (the CLI ``--read-only`` flag) every write
  check is SKIPPED — only pure-read checks (``discovery.identify``,
  ``freq.reverse_sync``) and observation-only checks run.
* TX-adjacent checks (``tx.ptt``, ``tuner.tune``) are BLOCKED without operator
  authorization and only ever reported as ``MANUAL_REQUIRED`` when authorized
  — they are NEVER actuated (no PTT keying, no tune cycle).

This module imports only the standard library, ``rigplane.core.*``,
``rigplane.profiles.control_domain`` (the shared control-shape interpreter
for declared bands), and ``rigplane.validation.*`` — it must not depend on
the CLI, backends, or runtime layers. The caller owns connection lifecycle.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any, TypeVar, cast

from rigplane.core.exceptions import (
    AuthenticationError,
    CommandError,
    CommandRejectedError,
    ModeReadbackError,
    ConnectionError as RigConnectionError,
    RigplaneError,
    TimeoutError as RigTimeoutError,
)
from rigplane.core.radio_protocol import (
    AntennaControlCapable,
    AudioCapable,
    DspControlCapable,
    LevelsCapable,
    ManagedTxApi,
    Radio,
    RepeaterControlCapable,
    RitXitCapable,
    ScopeCapable,
    SystemControlCapable,
    TransmitStateReadable,
    UsbAudioCapable,
)
from rigplane.core.tx_safety import TxOutcome, TxOwner, TxSource, TxTransition
from rigplane.core.types import AgcMode
from rigplane.profiles.control_domain import control_display_band
from rigplane.validation.interactive import InteractivePrompter
from rigplane.validation.registry import CheckKind, CheckSpec, ValueRule, get_spec
from rigplane.validation.runner import _is_authorized, _is_safety_gated
from rigplane.validation.schema import (
    CapabilityDeclaration,
    CapabilityDeclarationEntry,
    CheckResult,
    CheckStatus,
    FailureDomain,
    LevelResult,
    MatrixTemplate,
    OperatorSafetyBlock,
    RmvrOutcome,
    ValidationLevel,
)

if TYPE_CHECKING:
    from rigplane.audio.usb_driver import AudioStartFailureReason

__all__ = ["execute_hardware_checks", "DEFAULT_PER_CHECK_TIMEOUT"]

DEFAULT_PER_CHECK_TIMEOUT = 5.0

_LOGGER = logging.getLogger("rigplane.validation")

T = TypeVar("T")

# Exceptions handled by the best-effort restore path; never escapes ``finally``.
# ``ValueError``/``TypeError`` are included because command encoders raise them
# for out-of-band values (MOR-659: a 16.5 Hz tone readback aborted a whole run).
_RESTORE_ERRORS = (
    asyncio.TimeoutError,
    RigTimeoutError,
    RigplaneError,
    RigConnectionError,
    AuthenticationError,
    CommandError,
    OSError,
    ValueError,
    TypeError,
)

# Capability tag -> capability Protocol used for runtime ``isinstance`` checks.
# ``tx`` intentionally has no protocol (tag-only).
_CAP_PROTOCOL: dict[str, type] = {
    "audio": AudioCapable,
    "scope": ScopeCapable,
    "tuner": SystemControlCapable,
    "rf_gain": LevelsCapable,
    "af_level": LevelsCapable,
    "squelch": LevelsCapable,
    "nb": LevelsCapable,
    "nr": LevelsCapable,
    "attenuator": AntennaControlCapable,
    "preamp": AntennaControlCapable,
    "antenna": AntennaControlCapable,
    "rx_antenna": AntennaControlCapable,
    "filter_width": DspControlCapable,
    "agc": DspControlCapable,
    "notch": DspControlCapable,
    "apf": DspControlCapable,
    "pbt": DspControlCapable,
    "digisel": DspControlCapable,
    "ip_plus": DspControlCapable,
    "rit": RitXitCapable,
    "xit": RitXitCapable,
}


# Operator-perception prompts (MOR-667). These checks have NO software readback
# — only a human watching the rig can confirm them — so in ``--interactive`` mode
# the harness asks the operator a yes/no question and records PASS/FAIL instead of
# the default MANUAL_REQUIRED. A check_id without an entry here keeps
# MANUAL_REQUIRED even under ``--interactive``.
_PERCEPTION_PROMPTS: dict[str, str] = {
    "audio.rx": (
        "Listen to the radio's RX audio (speaker/headphones). "
        "Do you hear receive audio? [y/N] "
    ),
    "scope.capture": (
        "Look at the radio's panadapter/spectrum scope. "
        "Do you see the spectrum sweeping? [y/N] "
    ),
    "bsr.select": (
        "Trigger the band-stack select on the rig and watch the band display. "
        "Did the band change as expected? [y/N] "
    ),
}


# MOR-666 — TX actuation. The pre-TX gate prompt is asked ONCE per run via the
# MOR-667 ``confirm()`` primitive, which ALWAYS reads a real answer and IGNORES
# ``--assume-yes`` — an unattended run can therefore never key the transmitter.
_TX_ACTUATE_CONFIRM_PROMPT = (
    "About to TRANSMIT on the connected antenna/dummy load at MINIMUM power "
    "for ~1-2s (PTT key + tuner tune-cycle). Type YES to proceed: "
)
# Minimum TX power on the normalised 0-255 scale (lowest practical key).
_TX_MIN_POWER = 0
# Brief PTT key duration (seconds) — shortest practical key for a valid check.
_TX_PTT_KEY_SECONDS = 1.0
# Tuner status codes (mirror ``commands/system.py``): 0=off, 1=on, 2=tune.
_TUNER_STATUS_TUNE = 2
# Bounded wait for the tune-cycle to settle before reading status back.
_TUNER_SETTLE_SECONDS = 1.0

# The check_ids whose actuation transmits; gated by ``--tx-actuate`` + confirm.
# VOX is deliberately excluded (stays MANUAL — out of MOR-666 scope).
_TX_ACTUATE_CHECK_IDS = frozenset({"tx.ptt", "tuner.tune"})

# MOR-1222 — one TX identity for the whole validation process, minted here for
# the same reason the CLI mints ``_CLI_TX_OWNER`` once (MOR-1170): the
# supervisor matches a release against the owner that TOOK the lease, so a
# per-actuation owner could miss its own lease and strand the rig keyed.
# ``rigplane validate`` is a one-shot process, so one process is one TX session.
# ``TxSource`` has no validation member and this deliberately adds none — the
# harness is an in-process consumer of the public SDK surface, exactly as the
# CLI is, so it borrows ``SDK`` and distinguishes itself by the owner id.
_VALIDATION_TX_OWNER = TxOwner(TxSource.SDK, f"validation:{uuid.uuid4().hex}")

# Supervisor outcomes that mean the request reached the transmitter: ACCEPTED
# for a state change, IDEMPOTENT for a request that found the rig already there.
_TX_ACCEPTED_OUTCOMES = frozenset({TxOutcome.ACCEPTED, TxOutcome.IDEMPOTENT})

# MOR-668 — RX-audio probes that run for real against a live captured RX-PCM
# window (supplied via ``audio_probe_frames``). ``audio.tx.byte_perfect`` is
# deliberately excluded: it needs a TX loopback and stays MANUAL/out of scope.
_LIVE_AUDIO_PROBE_CHECK_IDS = frozenset({"audio.rx.rms", "scope.fft.presence"})


def _template_has_tx_check(template: MatrixTemplate) -> bool:
    """True if the template contains a TX-actuatable check (tx.ptt/tuner.tune).

    Used to decide whether to ask the single pre-TX confirm at all — a run with
    no TX check never prompts the operator.
    """
    return any(
        entry.check_id in _TX_ACTUATE_CHECK_IDS
        and entry.declaration is not CapabilityDeclaration.UNSUPPORTED
        for entry in template.entries
    )


def _utcnow_iso() -> str:
    """Return the current UTC time as an ISO-8601 millisecond ``...Z`` string."""
    return (
        datetime.datetime.now(datetime.UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


async def execute_hardware_checks(
    radio: Radio,
    template: MatrixTemplate,
    safety: OperatorSafetyBlock,
    *,
    allow_writes: bool,
    per_check_timeout: float = DEFAULT_PER_CHECK_TIMEOUT,
    write_only_capabilities: frozenset[str] = frozenset(),
    fixed_value_checks: dict[str, str] = {},  # noqa: B006 -- read-only
    prompter: InteractivePrompter | None = None,
    tx_actuate: bool = False,
    audio_probe_frames: Sequence[bytes | None] | None = None,
    audio_probe_start_failure: AudioStartFailureReason | None = None,
    unpermitted_local_capture: bool = False,
) -> list[LevelResult]:
    """Run a template's checks against an already-connected ``radio``.

    Iterates ``template.entries`` in order, producing one :class:`CheckResult`
    per entry, then groups results by validation level (ascending, empty
    levels omitted, original order preserved within a level). Each result is
    stamped with ISO-8601 ``started_at``/``finished_at`` timestamps and a single
    INFO log line is emitted per check. The radio is assumed connected; this
    function neither connects nor disconnects.

    When *tx_actuate* is ``True`` (the caller has already verified the full
    opt-in gate stack, MOR-666) AND a *prompter* is supplied, the TX checks
    (``tx.ptt``/``tuner.tune``) may ACTUALLY transmit — but only after the
    operator types YES to a single pre-TX ``confirm()`` gate asked ONCE here,
    before any check runs. Without ``tx_actuate``, without a prompter, or on a
    declined confirm, the TX checks keep their MANUAL_REQUIRED behaviour and
    NEVER key the transmitter.

    When *audio_probe_frames* is supplied (MOR-668), it carries a window of
    REAL RX PCM already captured from a live audio session by the caller (the
    CLI hardware path owns opening/closing that RX session). The RX-audio
    probes (``audio.rx.rms`` / ``scope.fft.presence``) then run for real
    against those captured frames instead of staying MANUAL_REQUIRED. Without
    it (dry-run/CI, or a non-AudioCapable radio) those probes keep their
    MANUAL_REQUIRED behaviour. ``audio.tx.byte_perfect`` is out of scope here
    and is never run against live hardware (it needs TX loopback).

    *audio_probe_start_failure* (MOR-6423) states that the RX leg never
    started, with the audio start-failure reason: the two probes then FAIL
    saying so instead of calling the (empty) window silent. It means nothing
    without *audio_probe_frames*.

    *unpermitted_local_capture* (MOR-5507) qualifies that window: the caller
    states that this process has no OS microphone permission and that the
    window came from a local audio device, where the host then delivers
    bit-exact zeros in place of audio. Only such a window, and only when it
    is nothing but zeros, turns the two RX-audio probes from FAIL into SKIP
    with that reason. It means nothing without *audio_probe_frames*, and
    every other window keeps its measured verdict.

    *fixed_value_checks* (MOR-2105 part 2) names, by check_id, RMVR_SAFE_WRITE
    checks this radio has only one legal value for (e.g. IC-7300's
    scope_receiver.set/scope_dual.set — single receiver, single scope). Such
    a check reports SKIP, quoting the source, instead of flipping to a value
    the radio can never report back and reporting a false FAIL. Empty by
    default: every check uses the standard RMVR path.
    """
    # MOR-666: resolve the single pre-TX confirmation up front so it is asked at
    # most once per run (not per check). ``confirm()`` ignores ``--assume-yes``,
    # so an unattended run can never authorise transmission.
    tx_actuate_confirmed = False
    if tx_actuate and prompter is not None and _template_has_tx_check(template):
        tx_actuate_confirmed = prompter.confirm(_TX_ACTUATE_CONFIRM_PROMPT)

    by_level: dict[ValidationLevel, list[CheckResult]] = {}
    for entry in template.entries:
        started = _utcnow_iso()
        try:
            result = await _run_one_check(
                radio,
                entry,
                safety,
                allow_writes=allow_writes,
                per_check_timeout=per_check_timeout,
                write_only_capabilities=write_only_capabilities,
                fixed_value_checks=fixed_value_checks,
                prompter=prompter,
                tx_actuate_confirmed=tx_actuate_confirmed,
                audio_probe_frames=audio_probe_frames,
                audio_probe_start_failure=audio_probe_start_failure,
                unpermitted_local_capture=unpermitted_local_capture,
            )
        except Exception as exc:
            # Backstop (MOR-659): one raising check must never abort the
            # matrix — the artifact is ALWAYS produced. ``BaseException``
            # (KeyboardInterrupt/SystemExit/CancelledError) still propagates.
            _LOGGER.exception("validate check %s raised unexpectedly", entry.check_id)
            result = _base_result(
                entry,
                CheckStatus.FAIL,
                failure_domain=FailureDomain.COMMAND_EXECUTION,
                error=repr(exc),
            )
        finished = _utcnow_iso()
        result = dataclasses.replace(result, started_at=started, finished_at=finished)
        _LOGGER.info(
            "validate check %s -> %s (%s)",
            result.check_id,
            result.status.value,
            finished,
        )
        if result.status in {CheckStatus.FAIL, CheckStatus.BLOCKED}:
            _LOGGER.info(
                "validate check %s failure domain=%s error=%s",
                result.check_id,
                result.failure_domain.value if result.failure_domain else None,
                result.error,
            )
        by_level.setdefault(entry.level, []).append(result)
    return [
        LevelResult(level=level, checks=by_level[level]) for level in sorted(by_level)
    ]


def _capability_present(radio: Radio, entry: CapabilityDeclarationEntry) -> bool | None:
    """Return whether ``entry``'s capability is present, or None if untagged."""
    if not entry.capability:
        return None
    if entry.capability in radio.capabilities:
        return True
    proto = _CAP_PROTOCOL.get(entry.capability)
    if proto is not None and isinstance(radio, proto):
        return True
    return False


def _base_result(
    entry: CapabilityDeclarationEntry,
    status: CheckStatus,
    *,
    failure_domain: FailureDomain | None = None,
    evidence: dict[str, object] | None = None,
    error: str | None = None,
    outcome: RmvrOutcome | None = None,
) -> CheckResult:
    """Build a :class:`CheckResult` carrying ``entry``'s static fields.

    ``outcome`` is the internal-only ``CheckResult.outcome`` carrier
    (MOR-2103) -- every existing caller omits it and gets ``None``, exactly
    as before this parameter existed.
    """
    return CheckResult(
        check_id=entry.check_id,
        capability=entry.capability,
        level=entry.level,
        status=status,
        declaration=entry.declaration,
        summary=entry.summary,
        failure_domain=failure_domain,
        evidence=evidence or {},
        error=error,
        outcome=outcome,
    )


async def _run_one_check(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    safety: OperatorSafetyBlock,
    *,
    allow_writes: bool,
    per_check_timeout: float,
    write_only_capabilities: frozenset[str] = frozenset(),
    fixed_value_checks: dict[str, str] = {},  # noqa: B006 -- read-only
    prompter: InteractivePrompter | None = None,
    tx_actuate_confirmed: bool = False,
    audio_probe_frames: Sequence[bytes | None] | None = None,
    audio_probe_start_failure: AudioStartFailureReason | None = None,
    unpermitted_local_capture: bool = False,
) -> CheckResult:
    """Execute a single template entry, applying universal pre-gates first."""
    # Pre-gate 0: firm unsupported means the capability is absent from the
    # radio profile. Do not block it on TX authorization and do not touch radio I/O.
    if entry.declaration == CapabilityDeclaration.UNSUPPORTED:
        return _base_result(
            entry,
            CheckStatus.UNSUPPORTED,
            evidence={"declared": "unsupported"},
        )

    # Pre-gate 1: authorization for TX-adjacent checks.
    if _is_safety_gated(entry) and not _is_authorized(entry, safety):
        return _base_result(
            entry,
            CheckStatus.BLOCKED,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            evidence={"reason": "operator authorization required"},
        )

    # MOR-668: live RX-audio probes. When the caller captured a real RX-PCM
    # window (``audio_probe_frames``), run ``audio.rx.rms`` / ``scope.fft.presence``
    # for real against it instead of leaving them MANUAL_REQUIRED. Without a
    # captured window they fall through to MANUAL_REQUIRED below (today's
    # behaviour). ``audio.tx.byte_perfect`` is excluded (out of scope). This
    # measurement is pure (no radio I/O here) — the session was already opened
    # and torn down by the caller.
    if audio_probe_frames is not None and entry.check_id in _LIVE_AUDIO_PROBE_CHECK_IDS:
        return await _run_live_audio_probe(
            entry,
            audio_probe_frames,
            start_failure=audio_probe_start_failure,
            unpermitted_local_capture=unpermitted_local_capture,
        )

    # MOR-666: TX actuation. ONLY when the operator affirmatively confirmed the
    # pre-TX gate AND this is a TX-actuatable check, ACTUALLY transmit (key PTT
    # at minimum power / run a tune-cycle). This runs AFTER pre-gate 1, so the
    # operator must STILL be authorized (tx_allowed/tuner_allowed). Without an
    # affirmative confirm this branch is skipped and the check falls through to
    # MANUAL_REQUIRED below — the transmitter is never keyed.
    if tx_actuate_confirmed and entry.check_id in _TX_ACTUATE_CHECK_IDS:
        if entry.check_id == "tx.ptt":
            return await _actuate_tx_ptt(
                radio, entry, per_check_timeout=per_check_timeout
            )
        if entry.check_id == "tuner.tune":
            return await _actuate_tuner_tune(
                radio, entry, per_check_timeout=per_check_timeout
            )

    # Pre-gate 2: manual-required (authorized / non-TX-adjacent).
    if entry.declaration == CapabilityDeclaration.MANUAL_REQUIRED:
        return _manual_required_result(radio, entry, prompter=prompter)

    # Pre-gate 3: declared unsupported pending evidence.
    if entry.declaration == CapabilityDeclaration.UNSUPPORTED_PENDING_EVIDENCE:
        evidence: dict[str, object] = {"declared": "unsupported_pending_evidence"}
        present = _capability_present(radio, entry)
        if present is not None and entry.check_id == "scope.capture":
            evidence["scope_capability_present"] = present
        elif present is not None:
            evidence["capability_present"] = present
        # MOR-660: a confirmed-present capability IS the evidence the
        # declaration was "pending" — resolve PASS, not UNSUPPORTED.
        status = CheckStatus.PASS if present is True else CheckStatus.UNSUPPORTED
        return _base_result(entry, status, evidence=evidence)

    # Per-radio write-only classification (MOR-208): controls whose capability
    # is declared write-only route through set-and-observe (no read-first),
    # overriding any named RMVR handler. Falls through if the check has no spec.
    if entry.capability and entry.capability in write_only_capabilities:
        spec = get_spec(entry.check_id)
        if spec is not None:
            gate = _write_gate(radio, entry, allow_writes=allow_writes)
            if gate is not None:
                return gate
            return await _set_and_observe(
                radio, entry, spec, per_check_timeout=per_check_timeout
            )

    # Per-radio fixed-value classification (MOR-2105 part 2): a control this
    # radio has only one legal value for reports SKIP, naming the source,
    # instead of the RMVR cycle flipping to a value the radio can never
    # report back and reporting a false FAIL. Two sources, both checked
    # before any radio I/O and independent of --read-only:
    # - scope_receiver.set is DERIVED from RadioProfile.receiver_count (F1,
    #   owner ruling): a single-receiver radio already says so via
    #   receiver_count/supports_receiver, so this is not restated as TOML
    #   data that could silently disagree with it.
    # - every other entry is TOML-DECLARED, via [validation.fixed_value] in
    #   the rig TOML (fixed_value_checks, keyed by check_id -- finer than
    #   write_only_capabilities' per-capability grain above, since a
    #   capability like "scope" mixes fixed-value checks with genuinely
    #   multi-valued ones, e.g. scope_span.set), for a fact with no other
    #   home in RadioProfile (IC-7300's scope_dual.set: single scope).
    # Checked ahead of Pre-gate 4 (not inside a per-check_id handler) so it
    # applies uniformly whether or not entry.check_id has a named handler in
    # _SUPPORTED_HANDLERS -- a fixed-value declaration for one of those 15
    # would otherwise be silently ignored.
    if entry.check_id == "scope_receiver.set":
        receiver_count = getattr(
            getattr(radio, "profile", None), "receiver_count", None
        )
        if isinstance(receiver_count, int) and receiver_count <= 1:
            return _base_result(
                entry,
                CheckStatus.SKIP,
                evidence={
                    "reason": (
                        "scope_receiver.set is fixed-value: this radio's "
                        f"profile declares receiver_count={receiver_count}, "
                        "so there is no second receiver to select; not "
                        "attempting the flip"
                    )
                },
            )
    fixed_source = fixed_value_checks.get(entry.check_id)
    if fixed_source is not None:
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={
                "reason": (
                    f"{entry.check_id} is declared fixed-value (single "
                    f"legal value) by the profile, per {fixed_source}; "
                    "not attempting the flip"
                )
            },
        )

    # Pre-gate 4: SUPPORTED -> check-specific logic.
    handler = _SUPPORTED_HANDLERS.get(entry.check_id)
    if handler is None:
        spec = get_spec(entry.check_id)
        if spec is not None:
            return await _check_from_spec(
                radio,
                entry,
                spec,
                allow_writes=allow_writes,
                per_check_timeout=per_check_timeout,
                prompter=prompter,
            )
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={"reason": f"no hardware handler for check_id '{entry.check_id}'"},
        )
    return await handler(
        radio,
        entry,
        allow_writes=allow_writes,
        per_check_timeout=per_check_timeout,
    )


async def _run_live_audio_probe(
    entry: CapabilityDeclarationEntry,
    frames: Sequence[bytes | None],
    *,
    start_failure: AudioStartFailureReason | None = None,
    unpermitted_local_capture: bool = False,
) -> CheckResult:
    """Run a live RX-audio probe against ``frames`` (MOR-668).

    Delegates to the MOR-639/641 measurement logic, fed the LIVE captured RX
    PCM window instead of the deterministic fake backend. The probe functions
    build their own :class:`CheckResult` from the registry spec (same level /
    summary the template carries). Any unexpected error is contained into a
    FAIL result so the broader matrix is never aborted (MOR-659 backstop also
    covers this). ``unpermitted_local_capture`` reaches both probes alike
    (MOR-5507): they read the same window.
    """
    from rigplane.validation.audio_checks import (
        run_rx_rms_check_on_frames,
        run_scope_presence_check_on_frames,
    )

    if entry.check_id == "audio.rx.rms":
        return await run_rx_rms_check_on_frames(
            frames,
            start_failure=start_failure,
            unpermitted_local_capture=unpermitted_local_capture,
        )
    return await run_scope_presence_check_on_frames(
        frames,
        start_failure=start_failure,
        unpermitted_local_capture=unpermitted_local_capture,
    )


def _interactive_perception_result(
    entry: CapabilityDeclarationEntry, prompter: InteractivePrompter, prompt: str
) -> CheckResult:
    """Resolve a manual-perception check via an operator yes/no prompt (MOR-667).

    Asks the operator the perception question and records PASS (yes) or FAIL
    (no) with ``{operator_confirmed: <bool>, prompt: <text>}`` evidence. Performs
    NO actuation itself — the operator triggers and observes the rig; the harness
    only collects the verdict.
    """
    confirmed = prompter.ask(prompt)
    return _base_result(
        entry,
        CheckStatus.PASS if confirmed else CheckStatus.FAIL,
        failure_domain=None if confirmed else FailureDomain.COMMAND_EXECUTION,
        evidence={"operator_confirmed": confirmed, "prompt": prompt.strip()},
    )


def _manual_required_result(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    prompter: InteractivePrompter | None = None,
) -> CheckResult:
    """Build a MANUAL_REQUIRED result with read-only evidence enrichment.

    Performs NO actuation: never keys TX, never triggers a tune cycle, never
    starts a stream. When a *prompter* is supplied and this check has a
    perception prompt (``audio.rx``/``scope.capture``/``bsr.select``), resolve it
    to PASS/FAIL from the operator's answer instead of MANUAL_REQUIRED (MOR-667).
    """
    # MOR-667: operator-confirmed perception checks. TX-adjacent checks
    # (``tx.ptt``/``tuner.tune``) deliberately have NO perception prompt, so they
    # never become an auto-yes target and fall through to MANUAL_REQUIRED below.
    if prompter is not None:
        prompt = _PERCEPTION_PROMPTS.get(entry.check_id)
        if prompt is not None:
            return _interactive_perception_result(entry, prompter, prompt)

    if entry.check_id == "audio.rx":
        present = (
            isinstance(radio, AudioCapable | UsbAudioCapable)
            or "audio" in radio.capabilities
        )
        return _base_result(
            entry,
            CheckStatus.MANUAL_REQUIRED,
            evidence={"audio_capability_present": present},
        )
    if entry.check_id == "tuner.tune":
        return _base_result(
            entry,
            CheckStatus.MANUAL_REQUIRED,
            evidence={
                "tuner_status": radio.radio_state.tuner_status,
                "note": "tune cycle not auto-run (keys TX)",
            },
        )
    if entry.check_id == "tx.ptt":
        return _base_result(
            entry,
            CheckStatus.MANUAL_REQUIRED,
            evidence={
                "ptt": radio.radio_state.ptt,
                "note": "PTT not auto-keyed",
            },
        )
    if entry.check_id == "scope.capture":
        scope_present = _capability_present(radio, entry)
        evidence: dict[str, object] = {}
        if scope_present is not None:
            evidence["scope_capability_present"] = scope_present
        return _base_result(entry, CheckStatus.MANUAL_REQUIRED, evidence=evidence)
    return _base_result(entry, CheckStatus.MANUAL_REQUIRED)


# ---------------------------------------------------------------------------
# TX actuation handlers (MOR-666) — reached ONLY after the full gate stack and
# an explicit interactive confirm() YES. Each handler's teardown ATTEMPTS to
# leave the radio un-keyed with power restored via a ``finally`` that contains
# every ordinary ``Exception``. An unkey that failed or could not be confirmed
# is recorded (``unkeyed: False`` + ``unkey_error``) and FAILs the check —
# never a PASS on uncertain teardown. ``BaseException`` cancellation still
# propagates.
#
# MOR-1222: every PTT *assertion* below goes through the radio's managed TX
# supervisor when it publishes one. A raw ``set_ptt`` here took no lease, so
# nothing applied ``BACKEND_MAX_KEY_DOWN`` to the key and a SIGKILL between the
# key and the unkey left the rig transmitting with nothing in the product able
# to stop it; and the raw OFF could de-key another owner's *managed*
# transmission behind the supervisor's back (the MOR-1179 class of defect). The
# legacy write survives only where ``ManagedTxApi.bind`` returns ``None`` — a
# positive finding that the backend is unmanaged, never a fallback from a
# failed read.
#
# ``_actuate_tuner_tune`` asserts no PTT and is a documented carve-out; its
# docstring carries the reasoning and the named residual risk.
# ---------------------------------------------------------------------------


def _tx_refusal(transition: TxTransition, action: str) -> str | None:
    """An operator-facing reason when the supervisor refused, else ``None``."""
    if transition.outcome in _TX_ACCEPTED_OUTCOMES:
        return None
    return f"managed TX refused the {action} ({transition.outcome})"


async def _release_validation_lease(
    managed: ManagedTxApi,
    evidence: dict[str, object],
    *,
    per_check_timeout: float,
) -> bool:
    """Hand this harness's TX lease back. ALWAYS attempted, never gated.

    Called even after a REFUSED key: an unkey withheld on the theory that
    nothing was keyed is how a transmitter gets stranded, and asking the
    supervisor to release a lease this owner never took is free (it answers
    ``STALE`` and touches no wire).

    A refusal — or any release-path ``Exception`` — is recorded, never
    escalated. The OFF write rides the same wire as the key, so the release
    can fail with the backend's own transport error (a plain ``Exception``
    outside ``_RESTORE_ERRORS``, e.g. Yaesu ``CatTransportError``); raising it
    past the caller's ``finally`` would skip the power restore (MOR-1951).
    ``BaseException`` cancellation still propagates. ``force_unkey`` exists
    for a rig an *external* process left keyed (MOR-1182); reaching for it
    here would let the validation harness adopt — and de-key — a live
    transmission belonging to somebody else. This tool only ever releases
    keys it took itself.
    """
    try:
        transition = await asyncio.wait_for(
            managed.set_ptt(False), timeout=per_check_timeout
        )
    except Exception as exc:
        evidence["unkey_error"] = str(exc)
        return False
    refusal = _tx_refusal(transition, "release")
    if refusal is not None:
        evidence["unkey_error"] = refusal
        return False
    return True


async def _actuate_tx_ptt(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    per_check_timeout: float,
) -> CheckResult:
    """ACTUALLY key PTT briefly at minimum power, verify, then always unkey.

    Sequence: read original TX power → set power to MINIMUM → key PTT → brief
    wait → verify it keyed, preferring a real read-back
    (:meth:`~rigplane.core.radio_protocol.TransmitStateReadable.read_transmit_state`)
    over the legacy ``radio_state`` mirror on a backend that implements the
    protocol (MOR-1941 introduced the preference; MOR-2089 moved the
    capability check off a hardcoded ``get_ptt`` probe onto the protocol
    itself, so an Icom radio -- which never had ``get_ptt`` -- gets a real
    read too; see ``ptt_state_source`` in the evidence) → unkey → restore
    power.
    The unkey AND power-restore run in a ``finally`` that ALWAYS executes and
    never raises: each leg catches ``Exception`` — backend-agnostic, because a
    Yaesu ``CatTransportError`` from the unkey write itself is a plain
    ``Exception`` outside ``_RESTORE_ERRORS`` and must not skip the power
    restore (MOR-1951) — while ``BaseException`` cancellation still
    propagates. A failed or unconfirmed unkey is recorded (``unkeyed: False``
    + ``unkey_error``) and the check FAILs: the harness never reports a PASS
    on teardown it could not confirm, nor claims the radio is unkeyed when the
    wire write failed.

    MOR-1222: on a managed rig both the key and the unkey go through the
    supervisor under :data:`_VALIDATION_TX_OWNER`. A refused key is a FAIL, not
    a licence to write PTT directly — the supervisor refuses precisely when
    somebody else is on the air, which is the one moment a raw key is worst.
    """
    _set_ptt_attr = getattr(radio, "set_ptt", None)
    if not callable(_set_ptt_attr):
        return _base_result(
            entry,
            CheckStatus.UNSUPPORTED,
            evidence={"reason": "radio has no set_ptt op"},
        )
    set_ptt = cast(Callable[[bool], Awaitable[None]], _set_ptt_attr)
    # Bound before the power dance so a backend whose ``managed_tx`` accessor
    # raises fails the check with the rig still un-keyed. The run loop's
    # backstop turns that into an errored check; it must never read as
    # "unmanaged" and hand a supervised rig to the legacy write (MOR-1193).
    managed = ManagedTxApi.bind(radio, _VALIDATION_TX_OWNER)

    _get_power_attr = getattr(radio, "get_rf_power", None)
    _set_power_attr = getattr(radio, "set_rf_power", None)
    has_power = callable(_get_power_attr) and callable(_set_power_attr)
    get_power = cast(Callable[[], Awaitable[int]], _get_power_attr)
    set_power = cast(Callable[[int], Awaitable[None]], _set_power_attr)

    evidence: dict[str, object] = {
        "tx_actuated": True,
        "keyed": False,
        "managed_tx": managed is not None,
    }
    original_power: int | None = None
    power_set_to_min = False
    keyed = False
    verify_error: str | None = None
    key_refusal: str | None = None

    if has_power:
        original_power, fail = await _guard(
            get_power(), entry, per_check_timeout=per_check_timeout
        )
        if fail is None and original_power is not None:
            evidence["original_power"] = original_power
            _, pf = await _guard(
                set_power(_TX_MIN_POWER),
                entry,
                per_check_timeout=per_check_timeout,
            )
            power_set_to_min = pf is None
            evidence["power_set_to_min"] = power_set_to_min
            if pf is not None:
                evidence["power_set_error"] = pf.error
        else:
            if fail is not None:
                evidence["power_read_error"] = fail.error

    # Harm reduction: if the radio HAS power control but we could not confirm
    # it is at minimum (read or set failed), refuse to transmit at an unknown
    # (possibly full) power. Minimum-power-first is part of the TX-actuate
    # safety contract, not just best-effort. (A radio with no power API at all
    # still actuates — power can't be controlled there; the operator opted in.)
    if has_power and not power_set_to_min:
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            evidence=evidence,
            error="refusing to transmit: could not set TX power to minimum",
        )

    try:
        # Key the transmitter — through the supervisor when there is one, so
        # the emission carries a lease, an owner and a max-key-down watchdog.
        if managed is None:
            await asyncio.wait_for(set_ptt(True), timeout=per_check_timeout)
        else:
            transition = await asyncio.wait_for(
                managed.set_ptt(True), timeout=per_check_timeout
            )
            key_refusal = _tx_refusal(transition, "key")
            if key_refusal is not None:
                evidence["key_refused"] = key_refusal
        if key_refusal is None:
            keyed = True
            # Brief, bounded key window. Note: when the read-back below runs,
            # the window is no longer bounded by ``_TX_PTT_KEY_SECONDS``
            # alone — the read carries its own ``per_check_timeout`` budget,
            # so worst case this stretches from ~1.0 s to ~1.0 s +
            # ``per_check_timeout`` (default 5.0 s -> ~6.0 s total) at
            # minimum power. Deliberately left unbounded beyond that shared
            # budget rather than adding a second timeout constant: every
            # other read/write in this function already spends up to
            # ``per_check_timeout``, and the ``finally`` below unkeys and
            # restores power unconditionally regardless of how long this
            # takes (MOR-1941 review).
            await asyncio.sleep(_TX_PTT_KEY_SECONDS)
            # Verify the keyed state from a real read-back where the backend
            # implements ``TransmitStateReadable`` (MOR-1914), rather than
            # the legacy ``radio_state`` mirror (MOR-1941): some backends no
            # longer self-write that mirror from ``set_ptt``, so it is not
            # radio truth on its own. MOR-2089: this used to probe for a
            # ``get_ptt`` attribute, which no Icom backend defines, so on an
            # Icom the check fell back to the ``radio_state`` mirror instead
            # of any solicited read; on the IC-7300 bench that mirror read
            # ``False`` and a good key reported ``keyed: False``. The
            # capability check is now ``isinstance(radio,
            # TransmitStateReadable)``, which ``runtime.radio.CoreRadio``
            # satisfies too.
            #
            # Best-effort means genuinely best-effort: neither an exception
            # from ``read_transmit_state()`` nor a normal return with no
            # usable value (``TxStateReading.value is None`` -- a timed-out
            # or malformed reply) may report a confident "did not key" when
            # the write itself was accepted (``key_refusal is None`` already
            # means ``set_ptt(True)`` did not raise) -- reporting
            # ``keyed: false`` from a measurement that never happened would
            # be a fabricated observation, and a false negative at that, not
            # merely an unconfirmed positive. The canonical
            # ``core.tx_observation.TxStateReading`` contract distinguishes
            # an unavailable observation (``value is None``) from receiving
            # (``False``), so declining to say ``False`` follows the read
            # result. It does not license claiming the value was verified,
            # which is why the provenance tag below is not optional. So
            # either failure falls back to trusting the accepted write
            # (``ptt_state = True``), not to the mirror -- as fabricated a
            # signal as a bare ``False`` would be.
            #
            # A radio that does not implement ``TransmitStateReadable`` at
            # all is a distinct case: the mirror is reported (unchanged from
            # before this ticket), but ``ptt_read_unavailable`` says so in
            # the evidence -- a consumer must not have to already know that
            # ``ptt_state_source == "mirror"`` can mean "no read capability"
            # (MOR-2089).
            #
            # ``ptt_state_source`` records which of "readback" / "mirror" /
            # "unverified-write" produced the value, so neither failure mode
            # is silent -- see ``ptt_read_error`` / ``ptt_read_unavailable``.
            # Deliberately ``except Exception``, not ``_RESTORE_ERRORS``:
            # generic across backends, must not import a specific backend's
            # transport exception types (MOR-1941 review). Its own protocol
            # docstring is explicit that ``read_transmit_state()`` is not a
            # blanket "never raises" guarantee: besides the ahead-of-wire
            # ``_check_connected()`` precondition, ``CoreRadio`` can also
            # raise from a transport-recovery failure reached mid-send
            # (``runtime/_civ_rx.py: _send_civ_raw`` ->
            # ``_wait_for_civ_transport_recovery``) -- this catch is not
            # narrowed to either.
            ptt_state = bool(radio.radio_state.ptt)
            ptt_state_source = "mirror"
            if isinstance(radio, TransmitStateReadable):
                try:
                    reading = await asyncio.wait_for(
                        radio.read_transmit_state(), timeout=per_check_timeout
                    )
                except Exception as exc:
                    evidence["ptt_read_error"] = str(exc)
                    _LOGGER.warning(
                        "tx.ptt readback failed after a successful key; "
                        "trusting the accepted write rather than reporting "
                        "an unverified key as a failure: %s",
                        exc,
                    )
                    ptt_state = True
                    ptt_state_source = "unverified-write"
                else:
                    if reading.value is None:
                        evidence["ptt_read_error"] = reading.failure or "unverifiable"
                        _LOGGER.warning(
                            "tx.ptt readback returned no value after a "
                            "successful key (failure=%s); trusting the "
                            "accepted write rather than reporting an "
                            "unverified key as a failure",
                            reading.failure,
                        )
                        ptt_state = True
                        ptt_state_source = "unverified-write"
                    else:
                        ptt_state = reading.value
                        ptt_state_source = "readback"
            else:
                evidence["ptt_read_unavailable"] = (
                    "radio does not implement TransmitStateReadable"
                )
                _LOGGER.warning(
                    "tx.ptt has no TransmitStateReadable capability; "
                    "falling back to the radio_state mirror (%s), which is "
                    "not a solicited read of radio truth",
                    ptt_state,
                )
            evidence["ptt_state"] = ptt_state
            evidence["ptt_state_source"] = ptt_state_source
            keyed = ptt_state
            evidence["keyed"] = keyed
    except Exception as exc:
        # Backend-agnostic containment (MOR-1951): a plain-``Exception``
        # transport failure must land in the evidence like every mapped error,
        # so the ``finally`` teardown below is legible on the result instead of
        # being discarded by the run-loop backstop. Cancellation
        # (``BaseException``) still propagates.
        verify_error = str(exc)
        evidence["actuate_error"] = verify_error
    finally:
        # ALWAYS attempt the unkey, no matter what — never gated on whether
        # the key was believed to succeed. A failed attempt is recorded
        # (``unkeyed: False`` + ``unkey_error``), never reported as success.
        unkeyed = False
        if managed is not None:
            unkeyed = await _release_validation_lease(
                managed, evidence, per_check_timeout=per_check_timeout
            )
        else:
            try:
                await asyncio.wait_for(set_ptt(False), timeout=per_check_timeout)
                unkeyed = True
            except Exception as exc:
                evidence["unkey_error"] = str(exc)
        evidence["unkeyed"] = unkeyed
        # ALWAYS restore the original power if we lowered it.
        power_restored = not power_set_to_min
        if has_power and power_set_to_min and original_power is not None:
            try:
                _, rf = await _guard(
                    set_power(original_power),
                    entry,
                    per_check_timeout=per_check_timeout,
                )
                power_restored = rf is None
                if rf is not None:
                    evidence["power_restore_error"] = rf.error
            except Exception as exc:
                evidence["power_restore_error"] = str(exc)
        evidence["power_restored"] = power_restored

    if key_refusal is not None:
        # The supervisor said no. Reported as a failed check — the one thing
        # that must NOT happen is a retry through the raw provider write.
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            evidence=evidence,
            error=f"refusing to transmit: {key_refusal}",
        )
    if verify_error is not None:
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            evidence=evidence,
            error=f"tx actuation failed: {verify_error}",
        )
    if keyed and bool(evidence.get("unkeyed")):
        return _base_result(entry, CheckStatus.PASS, evidence=evidence)
    unkey_error = evidence.get("unkey_error")
    if unkey_error:
        # MOR-1951: a failed/unconfirmed unkey must be legible in the error
        # itself, not only in evidence — the radio may still be keyed.
        error = f"unkey failed; radio may still be keyed: {unkey_error}"
    else:
        error = "PTT did not key/unkey cleanly"
    return _base_result(
        entry,
        CheckStatus.FAIL,
        failure_domain=FailureDomain.COMMAND_EXECUTION,
        evidence=evidence,
        error=error,
    )


async def _actuate_tuner_tune(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    per_check_timeout: float,
) -> CheckResult:
    """ACTUALLY run a tuner tune-cycle (``set_tuner_status(2)``) and verify.

    The tuner keys TX into the connected load; this is gated behind the same
    pre-TX confirm as ``tx.ptt``. After triggering the cycle we wait a bounded
    settle window, read the tuner status back (best-effort), and record it. A
    NAK/timeout-free trigger is the PASS signal — the radio's own readback can
    report transient/idle states once the cycle completes.

    **Documented carve-out from MOR-1222's managed-TX routing.** Unlike
    ``tx.ptt``, this path asserts no PTT: the tune cycle is a
    radio-internal EXTERNAL-class RF event, and a supervisor lease here
    would assert an operator-power key into an unmatched load legacy never
    had (the recorded MOR-1222 decision). So this actuator keeps legacy
    behaviour verbatim (``set_tuner_status`` only, no lease, no PTT write).
    Residual risk: no lease means no ``BACKEND_MAX_KEY_DOWN``; the
    firmware-managed hazard (autonomous key/sweep/unkey timing) is
    UNVERIFIED on hardware, not asserted as safe.
    """
    _set_tuner_attr = getattr(radio, "set_tuner_status", None)
    if not callable(_set_tuner_attr):
        return _base_result(
            entry,
            CheckStatus.UNSUPPORTED,
            evidence={"reason": "radio has no set_tuner_status op"},
        )
    set_tuner = cast(Callable[[int], Awaitable[None]], _set_tuner_attr)

    evidence: dict[str, object] = {"tx_actuated": True}
    _, fail = await _guard(
        set_tuner(_TUNER_STATUS_TUNE),
        entry,
        per_check_timeout=per_check_timeout,
    )
    if fail is not None:
        evidence["tune_error"] = fail.error
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=fail.failure_domain,
            evidence=evidence,
            error=fail.error,
        )
    evidence["tune_triggered"] = True

    # Bounded settle, then best-effort readback (never the pass/fail driver).
    await asyncio.sleep(_TUNER_SETTLE_SECONDS)
    _get_tuner_attr = getattr(radio, "get_tuner_status", None)
    if callable(_get_tuner_attr):
        get_tuner = cast(Callable[[], Awaitable[int]], _get_tuner_attr)
        try:
            status, sf = await _guard(
                get_tuner(),
                entry,
                per_check_timeout=per_check_timeout,
            )
            if sf is None:
                evidence["tuner_status_readback"] = status
            else:
                evidence["tuner_status_read_error"] = sf.error
        except Exception as exc:
            # Best-effort readback (MOR-1951): a backend transport error
            # outside ``_guard``'s mapped family must be recorded as evidence,
            # not discard the PASS the successful trigger earned.
            evidence["tuner_status_read_error"] = str(exc)
    return _base_result(entry, CheckStatus.PASS, evidence=evidence)


async def _guard(
    coro: Awaitable[T],
    entry: CapabilityDeclarationEntry,
    *,
    per_check_timeout: float,
) -> tuple[T | None, CheckResult | None]:
    """Await a radio coroutine, mapping failures to a :class:`CheckResult`.

    Returns ``(value, None)`` on success or ``(None, failure_result)`` on any
    handled error. Never swallows ``KeyboardInterrupt``/``SystemExit``.

    The returned ``CheckResult.outcome`` (MOR-2103) is set structurally, at
    the point each exception is caught, for the two cases an RMVR write or
    verify-read leg can positively identify: a per-check timeout, or a
    :class:`CommandRejectedError`. Every other except clause below leaves it
    at its default ``None`` -- ``_guard`` does not guess; a caller that
    wants a label for those must not invent one either (see
    ``_rmvr_failure_outcome`` in this module).
    """
    try:
        value = await asyncio.wait_for(coro, timeout=per_check_timeout)
        return value, None
    except (asyncio.TimeoutError, RigTimeoutError):
        return None, _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            error=f"timeout after {per_check_timeout}s",
            outcome=RmvrOutcome.TIMED_OUT,
        )
    except (RigConnectionError, AuthenticationError) as exc:
        return None, _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.TRANSPORT,
            error=str(exc),
        )
    except CommandRejectedError as exc:
        return None, _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            error=str(exc),
            outcome=RmvrOutcome.REJECTED,
        )
    except ModeReadbackError as exc:
        return None, _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.READBACK,
            error=str(exc),
            evidence={
                "requested_mode": exc.requested_mode,
                "readback_mode": exc.observed_mode,
            },
        )
    except CommandError as exc:
        return None, _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            error=str(exc),
        )
    except NotImplementedError as exc:
        # MOR-670: a radio op may deliberately ``raise NotImplementedError`` to
        # signal "this model does not implement this op" (e.g.
        # ``FtX1Radio.get_vfo_slot`` — no VFO-slot concept). That is
        # semantically UNSUPPORTED, NOT a COMMAND_EXECUTION failure: no command
        # ever reached the radio. Resolve the check to UNSUPPORTED (no
        # failure_domain) with the reason captured for the artifact.
        return None, _base_result(
            entry,
            CheckStatus.UNSUPPORTED,
            failure_domain=None,
            evidence={"reason": f"{entry.check_id} not implemented on this radio"},
            error=str(exc),
        )
    except RigplaneError as exc:
        return None, _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            error=str(exc),
        )
    except (ValueError, TypeError) as exc:
        # Command encoders raise these for out-of-band values (MOR-659:
        # set_tone_freq(16.5) -> ValueError); contain them per-check.
        return None, _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            error=str(exc),
        )


def _rmvr_failure_outcome(fail: CheckResult, *, leg: str) -> RmvrOutcome | None:
    """Read ``_guard``'s own RMVR classification for the write or
    verify-read leg, applying the one constraint ``_guard`` itself cannot
    know (MOR-2103).

    ``leg`` is ``"write"`` for the changed-value write, or ``"read"`` for
    the post-write verify read (the write already succeeded by the time
    this leg runs). ``fail.outcome`` was set structurally by ``_guard`` --
    at the point it caught the underlying exception, from the exception's
    type -- not re-derived here from ``failure_domain``, ``error`` text, or
    ``evidence``.

    The read leg can never report REJECTED: a read-leg failure happens
    after the write already succeeded, so a rejection there could never
    mean the write was refused -- a category error regardless of what
    ``_guard``'s classification says. TIMED_OUT is valid on either leg.
    """
    if leg == "read" and fail.outcome is RmvrOutcome.REJECTED:
        return None
    return fail.outcome


def _default_equal(a: T, b: T) -> bool:
    """Default equality comparator for RMVR readbacks."""
    return bool(a == b)


def _tolerant_equal(tol: int) -> Callable[[int, int], bool]:
    """Build a comparator treating values within ``tol`` as equal.

    Used for analog level controls where a real radio may quantize a written
    value, so an exact readback is not guaranteed. Evidence still records the
    exact original/changed/readback values.
    """

    def _eq(a: int, b: int) -> bool:
        return abs(int(a) - int(b)) <= tol

    return _eq


# MOR-2476 — the encoding comes from ``filter_width_encoding``; this is the
# interim for a radio with NO profile (cf. ``_PROFILELESS_LEVEL_RANGE``):
# below it a readback is a table index (0-23 on the FTX-1), never Hz (the
# smallest realistic Hz width is 50, Icom ``filter_width_min``).
_PROFILELESS_FILTER_WIDTH_INDEX_MAX = 30


def _nudge_filter_index(width: int) -> int:
    """Mutate a table-index width to a DIFFERENT in-range index.

    Steps ±5 toward 0 (wrap up near the floor); the old +200 produced an
    out-of-range index the radio ignored ("did not react").
    """
    return width - 5 if width >= 5 else width + 5


def _nudge_filter_hz(width: int) -> int:
    """Mutate an Hz width to a DIFFERENT value: the historical ±200 Hz nudge."""
    return width + 200 if width <= 2600 else width - 200


def _nudge_filter(width: int) -> int:
    """Mutate a filter width to a DIFFERENT value (profile-less interim).

    Picks the index vs Hz arm by value; a profiled radio branches on its
    declared encoding instead (see ``_check_filter_width_set``).
    """
    if width <= _PROFILELESS_FILTER_WIDTH_INDEX_MAX:
        return _nudge_filter_index(width)
    return _nudge_filter_hz(width)


# MOR-671 / MOR-2476 — the band comes from ``[controls.if_shift]``; this is
# the interim for a radio with NO profile (cf. ``_PROFILELESS_LEVEL_RANGE``):
# the FTX-1's symmetric +/-1200 Hz band, always restorable, never OOR.
_PROFILELESS_IF_SHIFT_LIMIT_HZ = 1200
_PROFILELESS_IF_SHIFT_NUDGE_HZ = 200


# MOR-679 / MOR-2476 — CW pitch is a sidetone frequency in Hz whose band
# comes from the active profile's ``[controls.cw_pitch]`` (normalized domain
# or legacy display pair), never from code constants. This value is a HARNESS
# nudge magnitude only — how far the RMVR mutation moves — quantized to a
# whole number of declared display steps when the profile declares a step.
_CW_PITCH_NUDGE_HZ = 50

_CW_PITCH_CONTROL_KEY = "cw_pitch"


def _resolve_cw_pitch_band(
    radio: Radio,
) -> tuple[Decimal, Decimal, Decimal | None] | None:
    """Resolve the profile-declared CW pitch band (display axis, Hz).

    Returns ``(min, max, step)`` from ``[controls.cw_pitch]`` in the active
    profile — a normalized domain yields the display band plus its declared
    step; a legacy display pair yields that band with no step — or ``None``
    when the profile declares no band (including a profile-less radio).
    """
    profile = getattr(radio, "profile", None)
    controls = getattr(profile, "controls", None)
    if not isinstance(controls, dict):
        return None
    return control_display_band(controls, _CW_PITCH_CONTROL_KEY)


def _cw_pitch_nudge(
    lo: Decimal, hi: Decimal, step: Decimal | None
) -> Callable[[Any], Any]:
    """Build a ``make_changed`` that nudges CW pitch inside ``[lo, hi]``.

    Moves by the harness magnitude — a WHOLE number of declared steps when
    the profile declares a display step (so the written value stays on the
    radio's lattice), by the raw magnitude for a stepless legacy band. If
    stepping up would exceed ``hi`` it steps DOWN instead. The result always
    differs from the original.
    """
    if step is not None and step > 0:
        magnitude = step * max(1, int(_CW_PITCH_NUDGE_HZ // step))
    else:
        magnitude = Decimal(_CW_PITCH_NUDGE_HZ)

    def _nudge(orig: Any) -> Any:
        value = Decimal(int(orig))
        result = value + magnitude if value + magnitude <= hi else value - magnitude
        return int(result) if result == result.to_integral_value() else result

    return _nudge


def _cw_pitch_band_midpoint(band: tuple[Decimal, Decimal, Decimal | None]) -> Decimal:
    """The band's midpoint, snapped down onto the step lattice when declared."""
    lo, hi, step = band
    midpoint = (lo + hi) / 2
    if step is not None and step > 0:
        midpoint = lo + ((midpoint - lo) // step) * step
    return midpoint


# MOR-695 / MOR-2476 — level RMVR value rules must respect the control's
# settable range, resolved from ``radio.profile.controls`` — never a
# hardcoded default for a profiled radio. The historical ``200 if v < 128
# else 50`` nudge assumes a 0-255 ICOM scale; on the Yaesu FTX-1 comp/nr/nb
# levels have SMALL ranges (nr/nb 0-10, comp 0-100), so the fixed nudge lands
# out of range, the radio ignores the write, and the readback equals the
# original -> false FAIL. A profile that declares no band for the control
# yields no band at all: the check SKIPs honestly instead of assuming one.
#
# Per level check, the ORDERED candidate control keys to look up in
# ``radio.profile.controls``. The IC-7610 uses ``nr_level``/``nb_level``/
# ``compressor_level``; the FTX-1 uses the shorter ``nr``/``nb`` (and a
# ``compressor_level`` block added by MOR-695). First key whose control table
# carries a declared band wins.
_LEVEL_RANGE_CANDIDATE_KEYS: dict[str, tuple[str, ...]] = {
    "rf_gain.set": ("rf_gain",),
    "af_level.set": ("af_level",),
    "rf_power.set": ("rf_power", "power_control"),
    "mic_gain.set": ("mic_gain",),
    "comp_level.set": ("compressor_level", "compressor", "comp"),
    "nr_level.set": ("nr_level", "nr"),
    "nb_level.set": ("nb_level", "nb"),
    # MOR-2476 — the nb.set/nr.set level fallback resolves the same bands.
    "nb.set": ("nb_level", "nb"),
    "nr.set": ("nr_level", "nr"),
    "squelch.set": ("squelch",),
}


def _declared_raw_band(control: object) -> tuple[int, int] | None:
    """The ``raw_min``/``raw_max`` pair when a control declares both.

    Level wire ops (``set_nr_level``, ``set_rf_power``, ``set_squelch``, ...)
    write the RAW scale, so a control declaring raw bounds resolves those —
    not its panel-display band — even when it also declares a legacy
    ``display_min``/``display_max`` pair (IC-7610 ``nr_level``: display 0-15
    over raw 0-255). Normalized domains carry the same raw pair.
    """
    if not isinstance(control, dict):
        return None
    lo, hi = control.get("raw_min"), control.get("raw_max")
    if (
        isinstance(lo, bool)
        or isinstance(hi, bool)
        or not isinstance(lo, int)
        or not isinstance(hi, int)
        or lo > hi
    ):
        return None
    return (lo, hi)


# Applies only to radios with NO profile. Owner decision of 2026-09-15:
# interim for MOR-2476, pending a radio-published band.
_PROFILELESS_LEVEL_RANGE: tuple[int, int] = (0, 255)


def _no_declared_range_reason(check_id: str, *, control: str | None = None) -> str:
    """The evidence reason for a check on a profiled radio whose control
    declares no band (a profile-less radio resolves
    ``_PROFILELESS_LEVEL_RANGE`` and never reaches this reason)."""
    key = control or (_LEVEL_RANGE_CANDIDATE_KEYS.get(check_id) or (check_id,))[0]
    return (
        f"no declared range for control '{key}' in the active profile; "
        "refusing to assume one"
    )


def _resolve_level_range(radio: Radio, check_id: str) -> tuple[int, int] | None:
    """Resolve a level check's settable band.

    A radio with no profile at all — no ``profile`` attribute, or ``profile``
    being ``None`` — resolves ``_PROFILELESS_LEVEL_RANGE``. A profiled radio
    walks the ordered candidate keys for ``check_id`` against
    ``radio.profile.controls`` and returns the first declared ``(min, max)``
    band on the RAW wire axis those ops write (see ``_declared_raw_band``),
    falling back to ``control_display_band`` for band-only declarations
    (``range_min``/``range_max``). Returns ``None`` — and the caller SKIPs —
    when the profile is present but declares no band for the control
    (MOR-2476: no assumed band for a profiled radio).
    """
    profile = getattr(radio, "profile", None)
    if profile is None:
        return _PROFILELESS_LEVEL_RANGE
    controls = getattr(profile, "controls", None)
    if not isinstance(controls, dict):
        return None
    for key in _LEVEL_RANGE_CANDIDATE_KEYS.get(check_id, ()):
        raw = _declared_raw_band(controls.get(key))
        if raw is not None:
            return raw
        band = control_display_band(controls, key)
        # ``control_display_band`` returns integral bounds for the
        # non-normalized shapes.
        if band is not None:
            return (int(band[0]), int(band[1]))
    return None


def _range_aware_level_nudge(lo: int, hi: int) -> Callable[[int], int]:
    """Build a ``make_changed`` that nudges a level inside ``[lo, hi]``.

    Steps by ``max(1, (hi - lo) // 10)``; if stepping up would exceed ``hi`` it
    steps DOWN instead. The result always differs from the original and always
    stays within ``[lo, hi]`` (the original is assumed in-band — the caller's
    ``restorable`` predicate SKIPs an out-of-band original before any write).
    """
    step = max(1, (hi - lo) // 10)

    def _nudge(orig: int) -> int:
        value = int(orig)
        if value + step <= hi:
            return value + step
        return value - step

    return _nudge


_IF_SHIFT_CONTROL_KEY = "if_shift"


def _resolve_if_shift_band(
    radio: Radio,
) -> tuple[Decimal, Decimal, Decimal | None] | None:
    """The ``[controls.if_shift]`` band, or ``None`` when undeclared.

    Mirrors ``_resolve_cw_pitch_band`` (profile-less radios yield ``None``).
    """
    profile = getattr(radio, "profile", None)
    controls = getattr(profile, "controls", None)
    if not isinstance(controls, dict):
        return None
    return control_display_band(controls, _IF_SHIFT_CONTROL_KEY)


def _nudge_if_shift(offset: int) -> int:
    """Mutate an IF-shift offset to a DIFFERENT in-range value.

    Profile-less interim: nudge by +200 Hz, but if that would exceed the
    +1200 Hz ceiling, step the other way (-200 Hz) instead. The original is
    assumed in-band (|offset| <= 1200), so the result is always within
    +/-1200 Hz and always differs from the original. NEVER writes out of
    range.
    """
    if int(offset) + _PROFILELESS_IF_SHIFT_NUDGE_HZ <= _PROFILELESS_IF_SHIFT_LIMIT_HZ:
        return int(offset) + _PROFILELESS_IF_SHIFT_NUDGE_HZ
    return int(offset) - _PROFILELESS_IF_SHIFT_NUDGE_HZ


def _filter_width_equal(a: int, b: int) -> bool:
    """Encoding-aware filter-width comparator (profile-less interim).

    A table index (FTX-1) reads back exactly, so require an exact match; an Hz
    width (Icom) may be quantized by the radio, so allow a 50 Hz tolerance.
    Both operands are small (index) only when neither exceeds the index ceiling.
    """
    ceiling = _PROFILELESS_FILTER_WIDTH_INDEX_MAX
    if int(a) <= ceiling and int(b) <= ceiling:
        return int(a) == int(b)
    return abs(int(a) - int(b)) <= 50


async def _read_modify_verify_restore(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    read: Callable[[], Awaitable[T]],
    write: Callable[[T], Awaitable[None]],
    make_changed: Callable[[T], T],
    per_check_timeout: float,
    equal: Callable[[T, T], bool] = _default_equal,
    extra_evidence: dict[str, object] | None = None,
    restorable: Callable[[T], bool] | None = None,
) -> CheckResult:
    """Read-modify-verify-restore an RX-safe control and report the outcome.

    Reads the original value, writes a different value, verifies the readback
    reacted, and always restores the original in a ``finally`` that never
    raises. The original is restored even if the write or readback failed.

    When ``restorable`` is given and rejects the original value (it is outside
    the control's settable band, so it could never be written back), the check
    SKIPs BEFORE any write — a non-destructive harness must never mutate the
    radio to a state it cannot restore from (MOR-659).
    """
    original, fail = await _guard(read(), entry, per_check_timeout=per_check_timeout)
    if fail is not None:
        return fail
    # ``original`` is a valid value (bool/0 included); cast for typing.
    original = cast(T, original)

    if restorable is not None and not restorable(original):
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={
                "original": original,
                "reason": (
                    "current value outside active settable domain; not mutated to "
                    "keep the run non-destructive"
                ),
            },
        )

    changed = make_changed(original)
    evidence: dict[str, object] = {"original": original, "changed": changed}
    if extra_evidence:
        evidence.update(extra_evidence)

    reacted = False
    readback: T | None = None
    restored = False
    outcome: CheckResult | None = None

    try:
        _, w_fail = await _guard(
            write(changed), entry, per_check_timeout=per_check_timeout
        )
        if w_fail is not None:
            evidence["write_error"] = w_fail.error
            outcome = w_fail
            write_outcome = _rmvr_failure_outcome(w_fail, leg="write")
            if write_outcome is not None:
                evidence["outcome"] = write_outcome.value
        else:
            readback, r_fail = await _guard(
                read(), entry, per_check_timeout=per_check_timeout
            )
            if r_fail is not None:
                evidence["readback_error"] = r_fail.error
                outcome = r_fail
                read_outcome = _rmvr_failure_outcome(r_fail, leg="read")
                if read_outcome is not None:
                    evidence["outcome"] = read_outcome.value
            else:
                evidence["readback"] = readback
                reacted = equal(cast(T, readback), changed)
    finally:
        # Best-effort restore that must never raise.
        try:
            _, restore_fail = await _guard(
                write(original), entry, per_check_timeout=per_check_timeout
            )
            if restore_fail is not None:
                evidence["restore_error"] = restore_fail.error
            else:
                ctrl, ctrl_fail = await _guard(
                    read(), entry, per_check_timeout=per_check_timeout
                )
                if ctrl_fail is not None:
                    evidence["restore_read_error"] = ctrl_fail.error
                else:
                    restored = equal(cast(T, ctrl), original)
                    evidence["restore_readback"] = ctrl
        except _RESTORE_ERRORS as exc:
            evidence["restore_error"] = str(exc)
        evidence["restored"] = restored

    if outcome is not None:
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=outcome.failure_domain,
            evidence=evidence,
            error=outcome.error,
        )
    if reacted and restored:
        return _base_result(entry, CheckStatus.PASS, evidence=evidence)
    if not reacted:
        evidence["outcome"] = RmvrOutcome.IGNORED.value
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.READBACK,
            evidence=evidence,
            error="control did not react: readback equals original",
        )
    return _base_result(
        entry,
        CheckStatus.FAIL,
        failure_domain=FailureDomain.READBACK,
        evidence=evidence,
        error="control reacted but restore failed",
    )


def _write_gate(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
) -> CheckResult | None:
    """Apply the allow_writes + capability-present gate for write checks.

    Returns a short-circuit :class:`CheckResult` (SKIP/UNSUPPORTED) or ``None``
    if the RMVR cycle should proceed.
    """
    if not allow_writes:
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={
                "reason": (
                    "writes disabled (--read-only); pass without --read-only "
                    f"to exercise {entry.check_id}"
                )
            },
        )
    present = _capability_present(radio, entry)
    if present is False:
        return _base_result(
            entry,
            CheckStatus.UNSUPPORTED,
            evidence={"capability_present": False},
        )
    return None


# ---------------------------------------------------------------------------
# Read-only handlers
# ---------------------------------------------------------------------------


async def _check_discovery_identify(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    if not radio.connected:
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.TRANSPORT,
            evidence={"connected": False, "model": radio.model},
            error="radio reports not connected",
        )
    freq, failure = await _guard(
        radio.get_freq(), entry, per_check_timeout=per_check_timeout
    )
    if failure is not None:
        return failure
    return _base_result(
        entry,
        CheckStatus.PASS,
        evidence={"connected": True, "model": radio.model, "freq_hz": freq},
    )


async def _check_freq_reverse_sync(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    command_freq, failure = await _guard(
        radio.get_freq(), entry, per_check_timeout=per_check_timeout
    )
    if failure is not None:
        return failure
    assert command_freq is not None
    state_freq = radio.radio_state.main.freq
    if state_freq == command_freq:
        return _base_result(
            entry,
            CheckStatus.PASS,
            evidence={
                "command_freq_hz": command_freq,
                "state_freq_hz": state_freq,
                "delta_hz": 0,
            },
        )
    return _base_result(
        entry,
        CheckStatus.FAIL,
        failure_domain=FailureDomain.STATE_PUBLISHING,
        evidence={
            "command_freq_hz": command_freq,
            "state_freq_hz": state_freq,
            "delta_hz": command_freq - state_freq,
        },
        error="core state frequency does not match the command-path read",
    )


# ---------------------------------------------------------------------------
# Write handlers (RMVR)
# ---------------------------------------------------------------------------


async def _check_freq_write(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    # ``freq.write`` is untagged (cap ""): gate on allow_writes only.
    if not allow_writes:
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={
                "reason": (
                    "writes disabled (--read-only); pass without --read-only "
                    "to exercise freq.write"
                )
            },
        )
    return await _read_modify_verify_restore(
        radio,
        entry,
        read=lambda: radio.get_freq(0),
        write=lambda value: radio.set_freq(value, 0),
        make_changed=lambda f: f + 1000,
        per_check_timeout=per_check_timeout,
    )


async def _check_mode_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    # ``mode.set`` is untagged (cap ""): gate on allow_writes only.
    if not allow_writes:
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={
                "reason": (
                    "writes disabled (--read-only); pass without --read-only "
                    "to exercise mode.set"
                )
            },
        )

    original, fail = await _guard(
        radio.get_mode(0), entry, per_check_timeout=per_check_timeout
    )
    if fail is not None:
        return fail
    assert original is not None
    orig_mode, orig_filter = original
    changed_mode = next(
        candidate for candidate in ("USB", "LSB", "CW", "AM") if candidate != orig_mode
    )

    evidence: dict[str, object] = {
        "original_mode": orig_mode,
        "original_filter": orig_filter,
        "changed_mode": changed_mode,
    }
    reacted = False
    restored = False
    outcome: CheckResult | None = None

    try:
        _, w_fail = await _guard(
            radio.set_mode(changed_mode, None, 0),
            entry,
            per_check_timeout=per_check_timeout,
        )
        if w_fail is not None:
            evidence["write_error"] = w_fail.error
            outcome = w_fail
            if (
                w_fail.failure_domain is FailureDomain.READBACK
                and "readback_mode" in w_fail.evidence
            ):
                evidence["readback_mode"] = w_fail.evidence["readback_mode"]
                if evidence["readback_mode"] == orig_mode:
                    evidence["outcome"] = RmvrOutcome.IGNORED.value
                    outcome = _base_result(
                        entry,
                        CheckStatus.FAIL,
                        failure_domain=FailureDomain.READBACK,
                        error="control did not react: readback equals original",
                    )
            write_outcome = _rmvr_failure_outcome(w_fail, leg="write")
            if write_outcome is not None:
                evidence["outcome"] = write_outcome.value
        else:
            readback, r_fail = await _guard(
                radio.get_mode(0), entry, per_check_timeout=per_check_timeout
            )
            if r_fail is not None:
                evidence["readback_error"] = r_fail.error
                outcome = r_fail
                read_outcome = _rmvr_failure_outcome(r_fail, leg="read")
                if read_outcome is not None:
                    evidence["outcome"] = read_outcome.value
            else:
                assert readback is not None
                evidence["readback_mode"] = readback[0]
                reacted = readback[0] == changed_mode
    finally:
        try:
            _, restore_fail = await _guard(
                radio.set_mode(orig_mode, orig_filter, 0),
                entry,
                per_check_timeout=per_check_timeout,
            )
            if restore_fail is not None:
                evidence["restore_error"] = restore_fail.error
            else:
                ctrl, ctrl_fail = await _guard(
                    radio.get_mode(0), entry, per_check_timeout=per_check_timeout
                )
                if ctrl_fail is not None:
                    evidence["restore_read_error"] = ctrl_fail.error
                else:
                    assert ctrl is not None
                    restored = ctrl[0] == orig_mode
        except _RESTORE_ERRORS as exc:
            evidence["restore_error"] = str(exc)
        evidence["restored"] = restored

    if outcome is not None:
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=outcome.failure_domain,
            evidence=evidence,
            error=outcome.error,
        )
    if reacted and restored:
        return _base_result(entry, CheckStatus.PASS, evidence=evidence)
    if not reacted:
        evidence["outcome"] = RmvrOutcome.IGNORED.value
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.READBACK,
            evidence=evidence,
            error="control did not react: readback equals original",
        )
    return _base_result(
        entry,
        CheckStatus.FAIL,
        failure_domain=FailureDomain.READBACK,
        evidence=evidence,
        error="control reacted but restore failed",
    )


async def _read_filter_width(radio: DspControlCapable) -> int:
    """Read the filter width for the RMVR cycle, after the None gate above."""
    width = await radio.get_filter_width(0)
    assert width is not None
    return width


async def _write_filter_width(radio: DspControlCapable, value: int) -> None:
    """Write a filter width during the RMVR cycle."""
    await radio.set_filter_width(value, 0)


async def _check_filter_width_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    dsp = cast(DspControlCapable, radio)
    original, fail = await _guard(
        dsp.get_filter_width(0), entry, per_check_timeout=per_check_timeout
    )
    if fail is not None:
        return fail
    if original is None:
        # FTX-1 in C4FM answers code 00, out of the width table, so the read
        # carries no Hz value: the RMVR cycle has no original to nudge or
        # restore from. SKIP with a reason before any write, using the same
        # ``reason`` evidence shape as the other SKIP paths in this module.
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={
                "reason": (
                    "filter_width.set skipped: get_filter_width returned no "
                    "width (unreadable for the current mode); not attempting "
                    "the RMVR cycle"
                )
            },
        )
    # MOR-2476 — the index vs Hz branch comes from the profile's declared
    # ``filter_width_encoding``; a radio with no profile keeps the legacy
    # value heuristic (see ``_nudge_filter``).
    make_changed: Callable[[int], int]
    width_equal: Callable[[int, int], bool]
    profile = getattr(radio, "profile", None)
    if profile is None:
        make_changed = _nudge_filter
        width_equal = _filter_width_equal
    elif getattr(profile, "filter_width_encoding", None) == "table_index":
        make_changed = _nudge_filter_index
        width_equal = _default_equal
    else:
        make_changed = _nudge_filter_hz
        # The registry ``filter_width.set`` tolerance for Hz widths.
        width_equal = _tolerant_equal(50)
    return await _read_modify_verify_restore(
        radio,
        entry,
        read=lambda: _read_filter_width(dsp),
        write=lambda value: _write_filter_width(dsp, value),
        make_changed=make_changed,
        equal=width_equal,
        per_check_timeout=per_check_timeout,
        restorable=lambda v: v is not None,
    )


async def _check_rf_gain_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    levels = cast(LevelsCapable, radio)
    band = _resolve_level_range(radio, entry.check_id)
    if band is None:
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={"reason": _no_declared_range_reason(entry.check_id)},
        )
    lo, hi = band
    return await _read_modify_verify_restore(
        radio,
        entry,
        read=lambda: levels.get_rf_gain(0),
        write=lambda value: levels.set_rf_gain(value, 0),
        make_changed=_range_aware_level_nudge(lo, hi),
        equal=_tolerant_equal(3),
        per_check_timeout=per_check_timeout,
        restorable=lambda v: lo <= v <= hi,
    )


async def _check_af_level_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    levels = cast(LevelsCapable, radio)
    band = _resolve_level_range(radio, entry.check_id)
    if band is None:
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={"reason": _no_declared_range_reason(entry.check_id)},
        )
    lo, hi = band
    return await _read_modify_verify_restore(
        radio,
        entry,
        read=lambda: levels.get_af_level(0),
        write=lambda value: levels.set_af_level(value, 0),
        make_changed=_range_aware_level_nudge(lo, hi),
        equal=_tolerant_equal(3),
        per_check_timeout=per_check_timeout,
        restorable=lambda v: lo <= v <= hi,
    )


def _merge_evidence(result: CheckResult, extra: dict[str, object]) -> CheckResult:
    """Return ``result`` with ``extra`` merged into its evidence dict."""
    if not extra:
        return result
    merged = dict(result.evidence)
    merged.update(extra)
    return dataclasses.replace(result, evidence=merged)


async def _preamp_rmvr(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    per_check_timeout: float,
) -> CheckResult:
    """The plain PREAMP read-modify-verify-restore cycle (no prerequisites)."""
    antenna = cast(AntennaControlCapable, radio)
    return await _read_modify_verify_restore(
        radio,
        entry,
        read=lambda: antenna.get_preamp(0),
        write=lambda value: antenna.set_preamp(value, 0),
        make_changed=lambda v: 1 if v == 0 else 0,
        per_check_timeout=per_check_timeout,
    )


async def _check_preamp_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    """RMVR the PREAMP, clearing the DIGI-SEL prerequisite first (MOR-665).

    The IC-7610 enforces PREAMP/DIGI-SEL mutual exclusion: setting PREAMP while
    DIGI-SEL (IP+) is ON raises ``CommandError``. When DIGI-SEL is ON the
    harness temporarily disables it, runs the normal PREAMP RMVR, then restores
    DIGI-SEL to its original ON state in a best-effort step that never raises.
    If DIGI-SEL is already OFF — or the radio does not support reading it —
    behaviour is identical to the plain RMVR.
    """
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate

    get_digisel = getattr(radio, "get_digisel", None)
    set_digisel = getattr(radio, "set_digisel", None)
    if not callable(get_digisel) or not callable(set_digisel):
        # Radio cannot report DIGI-SEL state — fall back to today's behaviour.
        return await _preamp_rmvr(radio, entry, per_check_timeout=per_check_timeout)

    digisel_on: bool | None = None
    ds_fail: CheckResult | None = None
    try:
        digisel_on, ds_fail = await _guard(
            cast(Awaitable[bool], get_digisel()),
            entry,
            per_check_timeout=per_check_timeout,
        )
    except Exception:  # noqa: BLE001 — any DIGI-SEL read error -> safe fallback.
        ds_fail = _base_result(entry, CheckStatus.FAIL)
    if ds_fail is not None:
        # DIGI-SEL read unsupported/failed — fall back, don't crash the check.
        return await _preamp_rmvr(radio, entry, per_check_timeout=per_check_timeout)

    if not digisel_on:
        result = await _preamp_rmvr(radio, entry, per_check_timeout=per_check_timeout)
        return _merge_evidence(result, {"digisel_was_on": False})

    # DIGI-SEL is ON: clear it, run the PREAMP RMVR, then always restore it.
    extra: dict[str, object] = {"digisel_was_on": True}
    _, clear_fail = await _guard(
        cast(Awaitable[None], set_digisel(False)),
        entry,
        per_check_timeout=per_check_timeout,
    )
    if clear_fail is not None:
        # Could not clear the prerequisite — fall back so PREAMP still runs.
        extra["digisel_clear_error"] = clear_fail.error
        result = await _preamp_rmvr(radio, entry, per_check_timeout=per_check_timeout)
        return _merge_evidence(result, extra)

    try:
        result = await _preamp_rmvr(radio, entry, per_check_timeout=per_check_timeout)
    finally:
        # Best-effort restore that must never raise (mirrors
        # ``_read_modify_verify_restore``): ``_guard`` maps the rig-error family,
        # and the surrounding ``except _RESTORE_ERRORS`` additionally contains a
        # bare ``OSError`` from the UDP send path so a mid-restore LAN drop can
        # never escape and leave DIGI-SEL in the wrong state.
        restored = False
        try:
            _, restore_fail = await _guard(
                cast(Awaitable[None], set_digisel(True)),
                entry,
                per_check_timeout=per_check_timeout,
            )
            if restore_fail is not None:
                extra["digisel_restore_error"] = restore_fail.error
            else:
                ctrl, ctrl_fail = await _guard(
                    cast(Awaitable[bool], get_digisel()),
                    entry,
                    per_check_timeout=per_check_timeout,
                )
                if ctrl_fail is not None:
                    extra["digisel_restore_read_error"] = ctrl_fail.error
                else:
                    restored = bool(ctrl)
        except _RESTORE_ERRORS as exc:
            extra["digisel_restore_error"] = str(exc)
        extra["digisel_restored"] = restored

    return _merge_evidence(result, extra)


def _attenuator_probe_value(values: tuple[int, ...], *, avoid: int | None) -> int:
    """An attenuator dB probe value from *values* (a profile's declared
    ``[attenuator] values`` domain, MOR-2086) that differs from ``avoid``,
    preferring a non-zero candidate -- never a hardcoded constant. Prefers
    non-zero for the same reason ``_agc_probe_value`` does: the meaningful
    RMVR probe is "turn the control on", not "turn it off" -- but with only
    one non-zero value declared and ``avoid`` equal to it, the only
    remaining candidate is 0, which this returns rather than raising.
    """
    candidates = (
        [v for v in values if v != avoid] if avoid is not None else list(values)
    )
    non_zero = [v for v in candidates if v != 0]
    return (non_zero or candidates or values)[0]


async def _check_attenuator_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    """RMVR the attenuator, boolean or level-based depending on the radio's
    declared attenuator domain.

    A profile declaring at most one non-zero ``[attenuator] values`` entry
    (every shipped CI-V/Yaesu profile except IC-7610: IC-7300/705/9700,
    FTX-1, X6100/X6200) makes the boolean form exactly equivalent to the
    level form -- "on" IS the single declared value -- so this stays on
    the boolean ``get_attenuator``/``set_attenuator`` RMVR, which every
    backend implements. Routing every profiled radio onto the level API
    unconditionally (an earlier version of this fix) regressed the FTX-1
    from PASS to UNSUPPORTED (MOR-2086 review, MOR-2095):
    ``backends/yaesu_cat/radio.py: YaesuCatRadio.get_attenuator_level``
    raises ``NotImplementedError("Attenuator level (Icom) not supported on
    Yaesu radios")`` even though ``rigs/ftx1.toml`` declares
    ``[attenuator] values = [0, 1]`` (a truthy, profile-backed domain) --
    the same downgrade shape MOR-499 already fixed once for ``nb.set``/
    ``nr.set`` (see ``tests/validation/test_hardware_ftx1.py``).

    A profile declaring more than one non-zero value (IC-7610's 3..45 dB
    steps -- the only shipped profile shaped this way, and always
    Icom/``CoreRadio``-backed, where ``get_attenuator_level`` is real) has
    no such equivalence, so only that case moves onto
    ``get_attenuator_level``/``set_attenuator_level``, the same resolution
    ``runtime/radio.py: CoreRadio.set_attenuator`` itself performs. A
    profile consulted but declaring no attenuator values at all is refused
    (SKIP), never a guess. A radio with no RigPlane profile at all
    (external Hamlib rigctld, e.g. ``RigctldClientRadio``, which never
    defines ``.profile`` -- the same duck-typed test ``_resolve_level_range``
    above already uses) keeps the boolean path unconditionally: there is
    no profile to consult, and non_zero is always empty for it, so it
    never reaches the level branch below.
    """
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    antenna = cast(AntennaControlCapable, radio)
    profile = getattr(radio, "profile", None)
    values = (
        tuple(getattr(profile, "att_values", None) or ()) if profile is not None else ()
    )
    if profile is not None and not values:
        # Data-driven only, same as CoreRadio.set_attenuator (MOR-2086): a
        # profile was consulted and declares nothing, so there is no safe
        # probe value to guess -- SKIP before any write rather than
        # falling back to a constant.
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={
                "reason": (
                    "profile declares no attenuator values; refusing to "
                    "guess a probe value (MOR-2086)"
                ),
            },
        )
    non_zero = [v for v in values if v != 0]
    if len(non_zero) > 1:
        return await _read_modify_verify_restore(
            radio,
            entry,
            read=lambda: antenna.get_attenuator_level(0),
            write=lambda value: antenna.set_attenuator_level(value, 0),
            make_changed=lambda current: _attenuator_probe_value(values, avoid=current),
            per_check_timeout=per_check_timeout,
        )
    return await _read_modify_verify_restore(
        radio,
        entry,
        read=lambda: antenna.get_attenuator(0),
        write=lambda value: antenna.set_attenuator(value, 0),
        make_changed=lambda b: not b,
        per_check_timeout=per_check_timeout,
    )


async def _check_notch_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    dsp = cast(DspControlCapable, radio)

    async def _read_notch_bool() -> bool:
        # The Yaesu/FTX-1 backend returns a compound ``(state, freq_index)``;
        # the Icom backend returns a plain bool. The check only toggles the
        # on/off state, so collapse the read to its bool component. ``freq`` is
        # preserved because ``set_manual_notch`` writes only the on/off state.
        value = await dsp.get_manual_notch(0)
        if isinstance(value, tuple):
            return bool(value[0])
        return bool(value)

    return await _read_modify_verify_restore(
        radio,
        entry,
        read=_read_notch_bool,
        write=lambda value: dsp.set_manual_notch(value, 0),
        make_changed=lambda b: not b,
        per_check_timeout=per_check_timeout,
    )


# MOR-2476 — the "on" probe comes from the profile band; this is the interim
# for a radio with NO profile (cf. ``_PROFILELESS_LEVEL_RANGE``): in range
# for both NB (0-10) and NR (0-15).
_PROFILELESS_NB_NR_TEST_LEVEL = 5


async def _check_blanker_reduction_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    name: str,
    per_check_timeout: float,
) -> CheckResult:
    """RMVR a noise blanker / noise reduction control.

    Prefers the boolean getter/setter (``get_nb``/``set_nb`` on Icom). When the
    radio exposes only the level variants (``get_nb_level``/``set_nb_level`` on
    the Yaesu/FTX-1 backend), fall back to those: toggle the level between off
    (0) and a representative on level, treating ``level > 0`` as "on" for the
    reaction comparison. Restores the original level on the way out.
    """
    bool_read = getattr(radio, f"get_{name}", None)
    bool_write = getattr(radio, f"set_{name}", None)
    if callable(bool_read) and callable(bool_write):
        return await _read_modify_verify_restore(
            radio,
            entry,
            read=lambda: cast(Awaitable[bool], bool_read()),
            write=cast(Callable[[bool], Awaitable[None]], bool_write),
            make_changed=lambda b: not b,
            per_check_timeout=per_check_timeout,
        )

    level_read = getattr(radio, f"get_{name}_level", None)
    level_write = getattr(radio, f"set_{name}_level", None)
    if callable(level_read) and callable(level_write):
        # MOR-2476 — probe an "on" level inside the profile-declared band; a
        # profiled radio declaring no band SKIPs instead of assuming one.
        band = _resolve_level_range(radio, entry.check_id)
        if band is None:
            return _base_result(
                entry,
                CheckStatus.SKIP,
                evidence={"reason": _no_declared_range_reason(entry.check_id)},
            )
        lo, hi = band
        if getattr(radio, "profile", None) is None:
            on_level = _PROFILELESS_NB_NR_TEST_LEVEL
        else:
            # Mid-band probe (this arm only runs when the original is 0);
            # yields the historical 5 for the FTX-1 0-10 band.
            on_level = min(hi, lo + max(1, (hi - lo) // 2))
        return await _read_modify_verify_restore(
            radio,
            entry,
            read=lambda: cast(Awaitable[int], level_read()),
            write=cast(Callable[[int], Awaitable[None]], level_write),
            make_changed=lambda v: 0 if v > 0 else on_level,
            per_check_timeout=per_check_timeout,
            extra_evidence={"readback_via": f"get_{name}_level"},
        )

    return _base_result(
        entry,
        CheckStatus.UNSUPPORTED,
        evidence={
            "reason": (
                f"radio exposes set_{name} but no get_{name} or "
                f"get_{name}_level readback"
            )
        },
    )


async def _check_nb_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    return await _check_blanker_reduction_set(
        radio, entry, name="nb", per_check_timeout=per_check_timeout
    )


async def _check_nr_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    return await _check_blanker_reduction_set(
        radio, entry, name="nr", per_check_timeout=per_check_timeout
    )


def _declared_agc_modes(radio: Radio) -> tuple[int, ...] | None:
    """Best-effort read of the connected radio's declared ``[agc] modes``.

    Mirrors the private attribute both validated seats already read
    internally (``IcomRadio._profile.agc_modes`` / ``YaesuCatRadio.
    _config.agc_modes``, MOR-1522) — there is no public cross-vendor
    accessor for a capability's declared domain today. Returns ``None``
    (domain unknown) rather than raising, matching this module's
    best-effort style for every other optional lookup (MOR-1529).
    """
    for attr in ("_profile", "_config"):
        holder = getattr(radio, attr, None)
        modes = getattr(holder, "agc_modes", None)
        if modes:
            return tuple(modes)
    return None


def _agc_probe_value(radio: Radio, *, avoid: int | None) -> int:
    """Derive a safe, non-OFF AGC probe value from the radio's OWN declared
    ``[agc] modes`` domain when discoverable, instead of always assuming the
    IC-7610-shaped ``AgcMode.FAST``/``SLOW`` constants (1/3) are legal for
    every radio — true for every currently-shipped profile by coincidence,
    but not by design (e.g. would break for a hypothetical profile whose
    domain excludes both). Shared by every AGC-mutation probe: the named
    RMVR handler (``_check_agc_set``), the generic RMVR dispatch fallback,
    and the write-only set-and-observe fallback (MOR-1529 / MOR-1547).

    ``avoid``, when given, is the current value the probe must differ from
    (an RMVR flip); ``None`` means there is no current reading to avoid (a
    write-only probe with no read-first).

    R1: prefers a non-OFF (0) candidate over ``avoid`` regardless. The
    ``test_agc_set_probe_never_lands_on_off_for_a_domain_that_declares_it``
    test pins this RX-safe choice for a declared domain whose first value is
    OFF.
    """
    modes = _declared_agc_modes(radio)
    if modes:
        candidates = (
            [m for m in modes if m != avoid] if avoid is not None else list(modes)
        )
        non_off = [m for m in candidates if m != 0]
        if candidates:
            return (non_off or candidates)[0]
    # No declared domain reachable (e.g. a bare test double) — fall back to
    # the two values every currently-shipped ``[agc] modes`` table happens
    # to include.
    if avoid is None:
        return int(AgcMode.FAST)
    return int(AgcMode.SLOW) if avoid != AgcMode.SLOW else int(AgcMode.FAST)


async def _check_agc_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    dsp = cast(DspControlCapable, radio)
    return await _read_modify_verify_restore(
        radio,
        entry,
        read=lambda: dsp.get_agc(0),
        write=lambda value: dsp.set_agc(value, 0),
        make_changed=lambda current: _agc_probe_value(radio, avoid=current),
        per_check_timeout=per_check_timeout,
    )


async def _check_rit_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    rit = cast(RitXitCapable, radio)
    return await _read_modify_verify_restore(
        radio,
        entry,
        read=rit.get_rit_frequency,
        write=rit.set_rit_frequency,
        make_changed=lambda v: v + 100,
        equal=_tolerant_equal(10),
        per_check_timeout=per_check_timeout,
    )


async def _check_xit_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    rit = cast(RitXitCapable, radio)
    return await _read_modify_verify_restore(
        radio,
        entry,
        read=rit.get_rit_tx_status,
        write=rit.set_rit_tx_status,
        make_changed=lambda b: not b,
        per_check_timeout=per_check_timeout,
    )


async def _drive_repeater_pair(
    repeater: RepeaterControlCapable,
    entry: CapabilityDeclarationEntry,
    *,
    tone: bool,
    tsql: bool,
    per_check_timeout: float,
) -> CheckResult | None:
    """Drive the (tone, tsql) pair to a representable target through the toggles.

    The FTX-1 carries both booleans in one ``CT`` select that has no code for
    tone-off/tsql-on, so the leg order is ONs before OFFs and tone before
    tsql: every intermediate request stays inside what ``CT`` can express on
    any CTCSS radio. *tone* False with *tsql* True is itself the
    non-representable target and is refused outright. Returns the first
    guard failure, or ``None`` when every leg landed.
    """
    if not tone and tsql:
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.COMMAND_EXECUTION,
            error="harness bug: (tone off, tsql on) is not representable",
        )
    # Lambdas, not coroutines: a leg must only be started once every earlier
    # leg landed (an early guard failure abandons the rest un-requested).
    legs: tuple[Callable[[], Awaitable[None]], ...] = tuple(
        leg
        for leg in (
            (lambda: repeater.set_repeater_tone(True, 0)) if tone else None,
            (lambda: repeater.set_repeater_tsql(True, 0)) if tsql else None,
            (lambda: repeater.set_repeater_tsql(False, 0)) if not tsql else None,
            (lambda: repeater.set_repeater_tone(False, 0)) if not tone else None,
        )
        if leg is not None
    )
    for leg in legs:
        _, fail = await _guard(leg(), entry, per_check_timeout=per_check_timeout)
        if fail is not None:
            return fail
    return None


async def _repeater_toggle_rmvr(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
    tsql: bool,
) -> CheckResult:
    """RMVR a repeater-tone toggle from a normalized (tone, tsql) start.

    Only radios whose tone and TSQL are one coupled ``CT`` select (declared
    via the ``sql_type`` capability — FTX-1) take this handler; the named
    entry points below route every other radio to the generic spec path.
    A blind TOGGLE_BOOL cycle from an arbitrary start can demand a write the
    ``CT`` select cannot express (it has no code for tone-off/tsql-on), so a
    start reading as that pair is SKIPped before the first write rather than
    normalized away from. Any other start is driven to (False, False) —
    representable on every CTCSS radio — toggled from there (the TSQL cycle
    turns encode on first), and driven back; the restore is only believed
    when the pair reads back equal to the start.
    """
    gate = _write_gate(radio, entry, allow_writes=allow_writes)
    if gate is not None:
        return gate
    repeater = cast(RepeaterControlCapable, radio)
    if not all(
        callable(getattr(repeater, op, None))
        for op in (
            "get_repeater_tone",
            "set_repeater_tone",
            "get_repeater_tsql",
            "set_repeater_tsql",
        )
    ):
        return _base_result(
            entry,
            CheckStatus.UNSUPPORTED,
            evidence={"reason": f"radio is missing get/set op for {entry.check_id}"},
        )
    # CT codes 3/4/5 (DCS / PR FREQ / REV TONE) have no two-boolean pair:
    # the Yaesu getters refuse loudly for them (MOR-2572). Gate on the CT
    # code itself before the first pair read — SKIP with the reason, not a
    # getter ValueError FAIL, and not a toggle over an invented OFF. Radios
    # without a ``read_sql_type`` read (the mock/generic shapes) keep the
    # start-pair read below as their gate.
    read_sql_type = getattr(repeater, "read_sql_type", None)
    if callable(read_sql_type):
        ct_code, fail = await _guard(
            read_sql_type(0), entry, per_check_timeout=per_check_timeout
        )
        if fail is not None:
            return fail
        if ct_code not in (0, 1, 2):
            return _base_result(
                entry,
                CheckStatus.SKIP,
                evidence={
                    "reason": (
                        f"CT squelch type code {ct_code} (DCS/PR FREQ/REV TONE) "
                        "has no tone/tsql pair; the toggle is not runnable in "
                        "this state"
                    )
                },
            )
    start_tone, fail = await _guard(
        repeater.get_repeater_tone(0), entry, per_check_timeout=per_check_timeout
    )
    if fail is not None:
        return fail
    start_tsql, fail = await _guard(
        repeater.get_repeater_tsql(0), entry, per_check_timeout=per_check_timeout
    )
    if fail is not None:
        return fail
    start_tone = bool(start_tone)
    start_tsql = bool(start_tsql)
    if not start_tone and start_tsql:
        # The coupled CT select has no (tone off, tsql on) code, so the
        # toggle could not be restored to this start. Decide before the
        # first write and SKIP — never normalize the radio away from a
        # state it cannot be driven back to.
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={
                "reason": (
                    "start state (tone off, tsql on) is not representable "
                    "on the coupled CT select; not attempting the toggle"
                ),
                "start_tone": start_tone,
                "start_tsql": start_tsql,
            },
        )

    result: CheckResult | None = None
    try:
        normalize_fail = await _drive_repeater_pair(
            repeater,
            entry,
            tone=False,
            tsql=False,
            per_check_timeout=per_check_timeout,
        )
        if normalize_fail is not None:
            result = normalize_fail
        elif tsql:

            async def _write_tsql(value: bool) -> None:
                if value:
                    # TSQL couples decode with encode on the FTX-1: turning
                    # it on from (False, False) must raise the tone first.
                    await repeater.set_repeater_tone(True, 0)
                await repeater.set_repeater_tsql(value, 0)

            result = await _read_modify_verify_restore(
                radio,
                entry,
                read=lambda: repeater.get_repeater_tsql(0),
                write=_write_tsql,
                make_changed=lambda b: not b,
                per_check_timeout=per_check_timeout,
            )
        else:
            result = await _read_modify_verify_restore(
                radio,
                entry,
                read=lambda: repeater.get_repeater_tone(0),
                write=lambda v: repeater.set_repeater_tone(v, 0),
                make_changed=lambda b: not b,
                per_check_timeout=per_check_timeout,
            )
    finally:
        # Best-effort restore of the start pair; never raises. The leg order
        # in ``_drive_repeater_pair`` keeps every intermediate request
        # representable, and the restore is only believed when the pair
        # reads back equal to the start — same read-back precedent as
        # ``_read_modify_verify_restore`` and ``_check_preamp_set``.
        restored_start = False
        try:
            restore_fail = await _drive_repeater_pair(
                repeater,
                entry,
                tone=start_tone,
                tsql=start_tsql,
                per_check_timeout=per_check_timeout,
            )
            if restore_fail is None:
                final_tone, read_fail = await _guard(
                    repeater.get_repeater_tone(0),
                    entry,
                    per_check_timeout=per_check_timeout,
                )
                final_tsql: object = None
                if read_fail is None:
                    final_tsql, read_fail = await _guard(
                        repeater.get_repeater_tsql(0),
                        entry,
                        per_check_timeout=per_check_timeout,
                    )
                restored_start = (
                    read_fail is None
                    and bool(final_tone) == start_tone
                    and bool(final_tsql) == start_tsql
                )
        except _RESTORE_ERRORS:
            restored_start = False
    assert result is not None
    result = _merge_evidence(
        result,
        {
            "start_tone": start_tone,
            "start_tsql": start_tsql,
            "restored_to_start": restored_start,
        },
    )
    if result.status is CheckStatus.PASS and not restored_start:
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=FailureDomain.READBACK,
            evidence=result.evidence,
            error="toggle verified but the start state could not be restored",
        )
    return result


async def _repeater_toggle_check(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
    tsql: bool,
) -> CheckResult:
    """Route ``repeater_tone.set`` / ``tsql.set``: the coupled-CT RMVR only
    runs on radios declaring ``sql_type`` (one coupled CT select, FTX-1);
    every other radio keeps the pre-MOR-2111 generic spec path."""
    if "sql_type" not in radio.capabilities:
        spec = get_spec(entry.check_id)
        if spec is not None:
            return await _check_from_spec(
                radio,
                entry,
                spec,
                allow_writes=allow_writes,
                per_check_timeout=per_check_timeout,
            )
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={"reason": f"no hardware handler for check_id '{entry.check_id}'"},
        )
    return await _repeater_toggle_rmvr(
        radio,
        entry,
        allow_writes=allow_writes,
        per_check_timeout=per_check_timeout,
        tsql=tsql,
    )


async def _check_repeater_tone_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    return await _repeater_toggle_check(
        radio,
        entry,
        allow_writes=allow_writes,
        per_check_timeout=per_check_timeout,
        tsql=False,
    )


async def _check_repeater_tsql_set(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    *,
    allow_writes: bool,
    per_check_timeout: float,
) -> CheckResult:
    return await _repeater_toggle_check(
        radio,
        entry,
        allow_writes=allow_writes,
        per_check_timeout=per_check_timeout,
        tsql=True,
    )


# ---------------------------------------------------------------------------
# Generic dispatch: value-rule map + _check_from_spec
# ---------------------------------------------------------------------------


def _declared_ctcss_tones_centihz(radio: Radio) -> tuple[int, ...]:
    """Return the active profile's exact CTCSS domain, or fail closed."""
    profile = getattr(radio, "profile", None)
    tones = getattr(profile, "ctcss_tones_centihz", None)
    if not isinstance(tones, tuple) or not tones:
        return ()
    if any(type(tone) is not int for tone in tones):
        return ()
    return tones


def _ctcss_probe_value(radio: Radio, *, avoid: int) -> int:
    """Choose a different tone from the active profile's exact domain."""
    for tone in _declared_ctcss_tones_centihz(radio):
        if tone != avoid:
            return tone
    raise ValueError("active profile has no alternate CTCSS tone")


def _ctcss_original_is_restorable(radio: Radio, value: object) -> bool:
    """Admit RMVR only when the original and an alternate are profile members."""
    if type(value) is not int:
        return False
    domain = _declared_ctcss_tones_centihz(radio)
    return value in domain and any(tone != value for tone in domain)


# Standalone test value to SET for a write-only control (no original is readable).
_WRITE_ONLY_TEST_VALUES: dict[str, Any] = {
    ValueRule.TOGGLE_BOOL: True,
    ValueRule.BUMP_HZ: 100,
    ValueRule.STEP_LEVEL_255: 100,
    ValueRule.NUDGE_FILTER: 2800,
    ValueRule.PREAMP_CYCLE: 1,
    # MOR-1547: dead in practice for AGC_FLIP — ``_set_and_observe``
    # unconditionally overrides this entry with ``_agc_probe_value``
    # (MOR-1529's non-OFF-preferring domain derivation) regardless of
    # whether a domain is discoverable; the dict is still consulted first
    # (``.get()`` below) but its result is always discarded for this rule,
    # mirroring the ``STEP_LEVEL_255`` range override further down. Retained
    # for documentation of the historical fallback value; when
    # ``_agc_probe_value`` itself cannot discover a domain, its own internal
    # fallback happens to equal this same constant — a coincidence of the
    # chosen value, not a shared code path.
    ValueRule.AGC_FLIP: int(AgcMode.FAST),
    ValueRule.VFO_AB_FLIP: "A",
    ValueRule.KEY_SPEED_WPM: 20,
    # T11 / MOR-646 — scope controls: index 1 and edge 1 are valid for every
    # scope preset surface; 0.0 dB is the neutral scope reference level.
    ValueRule.SCOPE_INDEX_FLIP: 1,
    ValueRule.SCOPE_EDGE_CYCLE: 1,
    ValueRule.SCOPE_REF_DB: 0.0,
    # MOR-671 — IF-shift in-band test value; contour on-state.
    ValueRule.SHIFT_HZ: 600,
    ValueRule.CONTOUR_FLIP: 1,
    # MOR-678 — MOD-input routing: LAN (index 3) is the documented digital
    # source and always a valid setting on DATA-OFF/1/2/3.
    ValueRule.MOD_SRC_FLIP: 3,
    # MOR-2476 — CW pitch has NO static entry: ``_set_and_observe`` derives
    # the probe from the profile-declared band midpoint (snapped onto the
    # declared step lattice) below; a profile declaring no band leaves the
    # probe undefined (UNSUPPORTED), never a hardcoded Hz constant.
}

# Benign value to restore a write-only control to afterwards (best-effort).
# Only defined where a clear neutral exists; absence => skip restore honestly.
_WRITE_ONLY_RESTORE: dict[str, Any] = {
    ValueRule.TOGGLE_BOOL: False,
    ValueRule.BUMP_HZ: 0,
}


# Maps each scalar ValueRule to a mutation lambda.
# MODE_CYCLE is deliberately absent: it is tuple-valued and handled exclusively
# by the bespoke _check_mode_set named handler.
_VALUE_RULE_FNS: dict[str, Callable[[Any], Any]] = {
    ValueRule.TOGGLE_BOOL: lambda b: not b,
    ValueRule.STEP_LEVEL_255: lambda v: 200 if v < 128 else 50,
    ValueRule.NUDGE_FILTER: _nudge_filter,
    ValueRule.PREAMP_CYCLE: lambda v: 1 if v == 0 else 0,
    # MOR-1547: dead in practice for AGC_FLIP — unreachable for check_id
    # "agc.set" today (the named ``_check_agc_set`` handler always wins), and
    # ``_check_from_spec`` unconditionally overrides this entry with
    # ``_agc_probe_value`` for any OTHER check_id sharing this value_rule,
    # regardless of whether a domain is discoverable (same override pattern
    # as the ``STEP_LEVEL_255`` range branch below). Retained for
    # documentation of the historical fallback value only.
    ValueRule.AGC_FLIP: lambda m: (
        int(AgcMode.SLOW) if m != AgcMode.SLOW else int(AgcMode.FAST)
    ),
    ValueRule.BUMP_HZ: lambda v: v + 100,
    # VFO slot select: "A" <-> "B".
    ValueRule.VFO_AB_FLIP: lambda s: "B" if str(s).upper() == "A" else "A",
    # CW keyer speed in WPM (real range 6-48): pick a DIFFERENT in-range value.
    ValueRule.KEY_SPEED_WPM: lambda w: 24 if int(w) != 24 else 20,
    # T11 / MOR-646 — scope controls.
    # Small 0-based preset/enum (receiver 0-1, mode 0-3, span 0-7, speed 0-2,
    # center_type 0-2, rbw 0-2): flip 0 <-> 1, in range for ALL of them.
    ValueRule.SCOPE_INDEX_FLIP: lambda v: 1 if int(v) == 0 else 0,
    # Fixed-edge selection is 1-BASED (1..4): cycle 1 <-> 2, never write 0.
    ValueRule.SCOPE_EDGE_CYCLE: lambda e: 2 if int(e) != 2 else 1,
    # Reference level in dB on the radio's 0.5 dB grid: hop between two
    # exact grid values so the readback comparison can stay exact.
    ValueRule.SCOPE_REF_DB: lambda r: 5.0 if float(r) != 5.0 else 0.0,
    # MOR-671 / MOR-2476 — IF-shift profile-less interim: nudge +/-200 Hz,
    # clamped to +/-1200 (never OOR). A profiled radio overrides this in
    # ``_check_from_spec`` with its declared ``[controls.if_shift]`` band.
    ValueRule.SHIFT_HZ: _nudge_if_shift,
    # MOR-671 — contour on/off: flip 0 <-> 1 (off <-> a valid on level).
    ValueRule.CONTOUR_FLIP: lambda v: 1 if int(v) == 0 else 0,
    # MOR-678 — MOD-input routing source select (enumerated, range 0-5).
    # Flip between two always-valid digital sources: USB (2) <-> LAN (3).
    # Never writes an invalid source; restores the original afterwards.
    ValueRule.MOD_SRC_FLIP: lambda v: 3 if int(v) != 3 else 2,
    # MOR-679 / MOR-2476 — CW pitch: no static mutation entry. The
    # profile-declared band (from ``[controls.cw_pitch]``) supplies the
    # mutation in ``_check_from_spec`` below; there is no hardcoded band.
    # MOR-672 — FTX-1 SQL-type select (CAT ``CT``): 0=off / 1=TONE / 2=TSQL.
    # Flip between the two always-valid active codes TONE (1) <-> TSQL (2);
    # never writes an invalid code; restores the original afterwards.
    ValueRule.SQL_TYPE_CYCLE: lambda v: 2 if int(v) != 2 else 1,
}

# Restore-safety predicates (MOR-659): when the CURRENT value of an RMVR
# control is outside its settable domain, the check must SKIP without writing
# because a test value could never be restored from.
_VALUE_RULE_RESTORABLE: dict[str, Callable[[Any], bool]] = {
    # MOR-672 — only the valid ``CT`` SQL-type codes (0=off / 1=TONE / 2=TSQL)
    # are restorable; an out-of-range read must SKIP rather than write.
    ValueRule.SQL_TYPE_CYCLE: lambda v: 0 <= int(v) <= 2,
}


async def _set_and_observe(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    spec: CheckSpec,
    *,
    per_check_timeout: float,
) -> CheckResult:
    """Verify a write-only control: SET a test value (no read-first), treat a
    NAK/timeout-free SET as success, best-effort restore to a benign default."""
    set_fn = getattr(radio, spec.set_op, None) if spec.set_op else None
    if not callable(set_fn):
        return _base_result(
            entry,
            CheckStatus.UNSUPPORTED,
            evidence={
                "reason": f"radio has no set op {spec.set_op!r} for write-only check"
            },
        )

    test_value = _WRITE_ONLY_TEST_VALUES.get(spec.value_rule)
    if spec.value_rule == ValueRule.AGC_FLIP:
        # MOR-1547: derive from the connected radio's own declared domain
        # instead of the hardcoded IC-7610 ``AgcMode.FAST`` dict entry above
        # — purely defensive today: no shipped profile's
        # ``[validation] write_only_controls`` actually includes "agc" (the
        # only radio that declares that section at all, X6200, lists
        # ``["rit", "xit", "notch"]``, per ``rigs/x6200.toml``), so this
        # branch is currently unreachable in production. Fixed anyway so a
        # future profile that DOES route "agc" through write-only
        # classification does not inherit the same hazard MOR-1529 fixed for
        # the named RMVR handler.
        test_value = _agc_probe_value(radio, avoid=None)
    elif spec.value_rule == ValueRule.TONE_FREQ_CYCLE:
        domain = _declared_ctcss_tones_centihz(radio)
        test_value = domain[0] if domain else None
    elif spec.value_rule == ValueRule.CW_PITCH_HZ:
        # MOR-2476 — the write-only probe is the profile-declared band's
        # midpoint, snapped onto the declared step lattice when the profile
        # declares a step. No declared band leaves test_value None, which
        # resolves UNSUPPORTED below — never a hardcoded Hz constant.
        band = _resolve_cw_pitch_band(radio)
        if band is not None:
            midpoint = _cw_pitch_band_midpoint(band)
            test_value = (
                int(midpoint) if midpoint == midpoint.to_integral_value() else midpoint
            )
    if test_value is None:
        return _base_result(
            entry,
            CheckStatus.UNSUPPORTED,
            evidence={
                "reason": f"no write-only test value for value_rule {spec.value_rule!r}"
            },
        )

    evidence: dict[str, object] = {
        "verification": "set_observe",
        "readback": "unavailable",
        "test_value": test_value,
        "handler": "set_and_observe",
        "value_rule": str(spec.value_rule),
    }

    _, fail = await _guard(
        cast(Awaitable[None], set_fn(test_value)),
        entry,
        per_check_timeout=per_check_timeout,
    )
    if fail is not None:
        evidence["set_error"] = fail.error
        return _base_result(
            entry,
            CheckStatus.FAIL,
            failure_domain=fail.failure_domain,
            evidence=evidence,
            error=fail.error,
        )

    evidence["set_accepted"] = True

    restore_value = _WRITE_ONLY_RESTORE.get(spec.value_rule)
    if restore_value is not None:
        _, r_fail = await _guard(
            cast(Awaitable[None], set_fn(restore_value)),
            entry,
            per_check_timeout=per_check_timeout,
        )
        evidence["restored"] = r_fail is None
        if r_fail is not None:
            evidence["restore_error"] = r_fail.error
        else:
            evidence["restore_value"] = restore_value
    else:
        evidence["restored"] = False
        evidence["restore_skipped"] = (
            f"no benign default for value_rule {spec.value_rule!r}"
        )

    return _base_result(entry, CheckStatus.PASS, evidence=evidence)


async def _check_from_spec(
    radio: Radio,
    entry: CapabilityDeclarationEntry,
    spec: CheckSpec,
    *,
    allow_writes: bool,
    per_check_timeout: float,
    prompter: InteractivePrompter | None = None,
) -> CheckResult:
    """Execute a check using a registry CheckSpec when no named handler exists."""
    if spec.kind is CheckKind.READ_ONLY:
        if spec.get_op is None:
            return _base_result(
                entry,
                CheckStatus.UNSUPPORTED,
                evidence={"reason": f"radio has no readable op {spec.get_op!r}"},
            )
        read_fn = getattr(radio, spec.get_op, None)
        if not callable(read_fn):
            return _base_result(
                entry,
                CheckStatus.UNSUPPORTED,
                evidence={"reason": f"radio has no readable op {spec.get_op!r}"},
            )
        value, fail = await _guard(
            cast(Awaitable[Any], read_fn()),
            entry,
            per_check_timeout=per_check_timeout,
        )
        if fail is not None:
            return fail
        return _base_result(
            entry,
            CheckStatus.PASS,
            evidence={
                "value": value,
                "op": spec.get_op,
                "handler": "generic",
                "kind": str(spec.kind),
            },
        )

    if spec.kind is CheckKind.RMVR_SAFE_WRITE:
        gate = _write_gate(radio, entry, allow_writes=allow_writes)
        if gate is not None:
            return gate
        read_fn = getattr(radio, spec.get_op, None) if spec.get_op else None
        write_fn = getattr(radio, spec.set_op, None) if spec.set_op else None
        if not callable(read_fn) or not callable(write_fn):
            return _base_result(
                entry,
                CheckStatus.UNSUPPORTED,
                evidence={
                    "reason": f"radio is missing get/set op for {entry.check_id}"
                },
            )
        make_changed = _VALUE_RULE_FNS.get(spec.value_rule)
        restorable = _VALUE_RULE_RESTORABLE.get(spec.value_rule)
        if spec.value_rule == ValueRule.TONE_FREQ_CYCLE:
            make_changed = lambda current: _ctcss_probe_value(  # noqa: E731
                radio, avoid=current
            )
            restorable = lambda value: _ctcss_original_is_restorable(  # noqa: E731
                radio, value
            )
        elif spec.value_rule == ValueRule.CW_PITCH_HZ:
            # MOR-2476 — the CW pitch band (and step, when declared) comes
            # from the active profile's ``[controls.cw_pitch]``; a profile
            # declaring no band SKIPs honestly rather than assume one.
            cw_band = _resolve_cw_pitch_band(radio)
            if cw_band is None:
                return _base_result(
                    entry,
                    CheckStatus.SKIP,
                    evidence={
                        "reason": _no_declared_range_reason(
                            entry.check_id, control=_CW_PITCH_CONTROL_KEY
                        )
                    },
                )
            cw_lo, cw_hi, cw_step = cw_band
            make_changed = _cw_pitch_nudge(cw_lo, cw_hi, cw_step)
            restorable = lambda value: cw_lo <= value <= cw_hi  # noqa: E731
        elif spec.value_rule == ValueRule.SHIFT_HZ:
            # MOR-2476 — the band comes from ``[controls.if_shift]``; no
            # declared band SKIPs, and a profile-less radio keeps the
            # interim ``_nudge_if_shift`` from ``_VALUE_RULE_FNS``.
            shift_band = _resolve_if_shift_band(radio)
            if shift_band is not None:
                lo, hi = int(shift_band[0]), int(shift_band[1])
                make_changed = _range_aware_level_nudge(lo, hi)
                restorable = lambda value: lo <= int(value) <= hi  # noqa: E731
            elif getattr(radio, "profile", None) is not None:
                return _base_result(
                    entry,
                    CheckStatus.SKIP,
                    evidence={
                        "reason": _no_declared_range_reason(
                            entry.check_id, control=_IF_SHIFT_CONTROL_KEY
                        )
                    },
                )
        elif make_changed is None:
            return _base_result(
                entry,
                CheckStatus.UNSUPPORTED,
                evidence={
                    "reason": f"value_rule {spec.value_rule!r} not supported by generic handler"
                },
            )
        extra_evidence: dict[str, object] = {
            "handler": "generic",
            "value_rule": str(spec.value_rule),
            "kind": str(spec.kind),
        }
        # MOR-1547 — AGC_FLIP must derive from the connected radio's own
        # declared ``[agc] modes`` domain instead of the hardcoded IC-7610
        # SLOW/FAST fallback in ``_VALUE_RULE_FNS`` above. Unreachable for
        # check_id "agc.set" today (the named ``_check_agc_set`` handler
        # always wins) but latent for any other check_id sharing this
        # value_rule, same hazard class MOR-1529 fixed for the named handler.
        if spec.value_rule == ValueRule.AGC_FLIP:
            make_changed = lambda current: _agc_probe_value(  # noqa: E731
                radio, avoid=current
            )
        # MOR-695 — level controls (STEP_LEVEL_255) must nudge inside the
        # control's settable band, not the fixed 0-255 ICOM scale. Resolve the
        # band from the radio profile and SKIP an out-of-band original rather
        # than risk an unrestorable write. MOR-2476: a profile declaring no
        # band SKIPs the check outright — no assumed 0-255.
        equal: Callable[[Any, Any], bool] = (
            _tolerant_equal(spec.tolerance) if spec.tolerance else _default_equal
        )
        if spec.value_rule == ValueRule.STEP_LEVEL_255:
            level_band = _resolve_level_range(radio, entry.check_id)
            if level_band is None:
                return _base_result(
                    entry,
                    CheckStatus.SKIP,
                    evidence={"reason": _no_declared_range_reason(entry.check_id)},
                )
            lo, hi = level_band
            make_changed = _range_aware_level_nudge(lo, hi)
            restorable = lambda v: lo <= int(v) <= hi  # noqa: E731
            extra_evidence["range_min"] = lo
            extra_evidence["range_max"] = hi
            # MOR-695 — some radios quantize the level to a coarse grid (e.g.
            # the IC-7610 nr_level snaps to a 16-unit grid on the 0-255 scale),
            # so an arbitrary written value can never read back exactly. Widen
            # the readback tolerance to ~half the grid step, scaled to the band,
            # while keeping the base tolerance for fine-grained controls
            # (e.g. FTX-1 levels on a 0-10 band, where ``(hi - lo) // 24 == 0``).
            level_tol = max(spec.tolerance or 3, (hi - lo) // 24)
            extra_evidence["tolerance"] = level_tol
            equal = _tolerant_equal(level_tol)
        _read_fn = read_fn
        _write_fn = write_fn
        return await _read_modify_verify_restore(
            radio,
            entry,
            read=lambda: cast(Awaitable[Any], _read_fn()),
            write=lambda v: cast(Awaitable[None], _write_fn(v)),
            make_changed=make_changed,
            equal=equal,
            per_check_timeout=per_check_timeout,
            extra_evidence=extra_evidence,
            restorable=restorable,
        )

    if spec.kind is CheckKind.WRITE_ONLY_OBSERVE:
        gate = _write_gate(radio, entry, allow_writes=allow_writes)
        if gate is not None:
            return gate
        return await _set_and_observe(
            radio, entry, spec, per_check_timeout=per_check_timeout
        )

    if spec.kind is CheckKind.MANUAL:
        return _manual_required_result(radio, entry, prompter=prompter)

    if spec.kind is CheckKind.AUDIO_PROBE:
        # Automated audio probes run in CI against FakeAudioBackend via
        # ``rigplane.validation.audio_checks`` — never auto-run on a live
        # radio. Generated templates declare them MANUAL_REQUIRED (pre-gate 2
        # above); this branch only fires for custom templates that mark an
        # AUDIO_PROBE check as supported.
        return _base_result(
            entry,
            CheckStatus.SKIP,
            evidence={
                "reason": (
                    "automated audio probe runs in CI via "
                    "rigplane.validation.audio_checks"
                )
            },
        )

    # CheckKind.TX_ADJACENT_BLOCKED (defensive)
    return _base_result(
        entry,
        CheckStatus.BLOCKED,
        failure_domain=FailureDomain.COMMAND_EXECUTION,
        evidence={"reason": "tx-adjacent blocked"},
    )


# Dispatch table for SUPPORTED check-specific handlers.
_SUPPORTED_HANDLERS: dict[
    str,
    Callable[..., Awaitable[CheckResult]],
] = {
    "discovery.identify": _check_discovery_identify,
    "freq.write": _check_freq_write,
    "freq.reverse_sync": _check_freq_reverse_sync,
    "mode.set": _check_mode_set,
    "filter_width.set": _check_filter_width_set,
    "rf_gain.set": _check_rf_gain_set,
    "af_level.set": _check_af_level_set,
    "preamp.set": _check_preamp_set,
    "attenuator.set": _check_attenuator_set,
    "notch.set": _check_notch_set,
    "nb.set": _check_nb_set,
    "nr.set": _check_nr_set,
    "agc.set": _check_agc_set,
    "rit.set": _check_rit_set,
    "xit.set": _check_xit_set,
    "repeater_tone.set": _check_repeater_tone_set,
    "tsql.set": _check_repeater_tsql_set,
}

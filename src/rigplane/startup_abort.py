"""Typed reason codes for refused start-ups (MOR-4972).

Core refuses to start a half-working server in a closed set of cases.
Every abort message keeps its existing wording and ends with the fixed
sentence ``Refusing to start a half-working server.``; immediately
before that sentence the producer appends one stable token naming the
cause::

    [reason=<code>]

where ``<code>`` is a :class:`StartupAbortReason` value. A supervising
program (RigPlane Pro) maps the cause from the code instead of guessing
from the English words. :func:`parse_startup_abort_reason` extracts the
code from an exit-detail string and returns ``None`` when the token is
absent (a message from before this scheme) or the code is unknown —
receivers tolerate the unknown.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Literal

from .core.serial_open import SerialOpenOsError, make_serial_open_os_error

__all__ = [
    "StartupAbortReason",
    "StartupAborted",
    "StartupCriticalReadFailure",
    "StartupExitEvent",
    "parse_startup_abort_reason",
    "parse_startup_os_error",
    "startup_abort_reason_token",
    "startup_os_error_token",
]


@dataclass(frozen=True)
class StartupCriticalReadFailure:
    """Total read attempts and web readiness gate seconds, including retries."""

    path: str
    command: str
    outcome: Literal["refused", "unanswered"]
    attempts: int
    elapsed_seconds: float


class StartupAborted(RuntimeError):
    """The existing startup abort, with optional machine-readable evidence."""

    def __init__(
        self, message: str, *, critical_read: StartupCriticalReadFailure | None = None
    ) -> None:
        super().__init__(message)
        self.critical_read = critical_read


@dataclass(frozen=True)
class StartupExitEvent:
    """One JSON stdout line for a critical-read startup exit in managed mode."""

    critical_read: StartupCriticalReadFailure
    message: str
    type: Literal["rigplane.startup.exit"] = "rigplane.startup.exit"
    exit_class: Literal["exited_with_code"] = "exited_with_code"
    exit_code: Literal[1] = 1

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), allow_nan=False)

    @classmethod
    def from_json(cls, line: str) -> StartupExitEvent | None:
        """Read known fields, ignoring extensions; reject unknown outcomes."""
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                return None
            if (
                event.get("type") != "rigplane.startup.exit"
                or event.get("exit_class") != "exited_with_code"
                or type(event.get("exit_code")) is not int
                or event["exit_code"] != 1
                or not isinstance(event.get("message"), str)
            ):
                return None
            failure = event.get("critical_read")
            if not isinstance(failure, dict):
                return None
            path, command = failure.get("path"), failure.get("command")
            outcome = failure.get("outcome")
            attempts, elapsed = failure.get("attempts"), failure.get("elapsed_seconds")
            if (
                not isinstance(path, str)
                or not isinstance(command, str)
                or outcome not in ("refused", "unanswered")
                or type(attempts) is not int
                or attempts < 1
                or type(elapsed) not in (int, float)
                or not math.isfinite(elapsed)
                or elapsed < 0
            ):
                return None
            return cls(
                critical_read=StartupCriticalReadFailure(
                    path=path,
                    command=command,
                    outcome=outcome,
                    attempts=attempts,
                    elapsed_seconds=float(elapsed),
                ),
                message=event["message"],
            )
        except (ValueError, OverflowError):
            return None


class StartupAbortReason(StrEnum):
    """Closed set of start-up abort causes (MOR-4972).

    Each member names its producer — the abort site that appends
    the ``[reason=<code>]`` token; some codes have two (the declared-read
    failure path and the gate's matching branch). No per-radio codes:
    a defect seen on one radio is labelled with the shared mechanism's
    code.
    """

    #: The web start-up gate's safety-critical path went unanswered
    #: through its attempt budget. Producer:
    #: ``web.web_startup._record_critical_startup_defect`` with its
    #: default code (the gate counts answer-window timeouts, not
    #: refusals, for this outcome).
    CRITICAL_PATH_UNANSWERED = "critical_path_unanswered"
    #: A declared read the radio refused (``?;`` / ``FA``).
    #: Producers: ``core.acquisition_scheduler.record_declared_read_failure``
    #: with ``reason="refused"``, and the web start-up gate
    #: (``web.web_startup._record_critical_startup_defect`` with
    #: ``reason_code=DECLARED_READ_REFUSED``) when the refusals of a
    #: safety-critical path reach its attempt budget — refusal wins
    #: over unanswered there, because the radio is answering.
    DECLARED_READ_REFUSED = "declared_read_refused"
    #: A declared read answered in another shape (unparseable frame).
    #: Producer: ``record_declared_read_failure`` with
    #: ``reason="malformed"``.
    DECLARED_READ_MALFORMED = "declared_read_malformed"
    #: A declared read never answered within its window. Producers:
    #: ``record_declared_read_failure`` with ``reason="timeout"``, and
    #: the rigctld client's direct ``record_startup_defect`` for its
    #: unanswered critical read (same unanswered-read mechanism).
    DECLARED_READ_TIMEOUT = "declared_read_timeout"
    #: The radio is not ready at the instant of the check. Producer:
    #: ``runtime.startup_checks.assert_radio_startup_ready``.
    RADIO_NOT_READY = "radio_not_ready"
    #: The radio never became fully ready within the wait. Producer:
    #: ``runtime.startup_checks.wait_for_radio_startup_ready``.
    RADIO_NOT_FULLY_READY = "radio_not_fully_ready"


_ABORT_REASON_RE = re.compile(r"\[reason=([A-Za-z0-9_]+)\]")
_OS_ERROR_RE = re.compile(r"\[os_error=([^\]\r\n]*)\]")


def startup_abort_reason_token(reason: StartupAbortReason | None) -> str:
    """Render the ``[reason=<code>]`` token producers append.

    Returns ``""`` when *reason* is ``None`` (a defect recorded before
    this scheme), so the message keeps its exact pre-scheme wording.
    """

    if reason is None:
        return ""
    return f" [reason={reason.value}]"


def parse_startup_abort_reason(detail: str) -> StartupAbortReason | None:
    """Extract the start-up abort code from an exit-detail string.

    Returns the matching :class:`StartupAbortReason`, or ``None`` when
    the detail carries no token (a pre-scheme message) or the code is
    not a member of the closed set. When the detail carries more than
    one token, the last one wins: the abort text embeds radio-controlled
    bytes (commands, frames) before the producer's own token, and the
    producer appends its token immediately before the fixed closing
    sentence.
    """

    matches = _ABORT_REASON_RE.findall(detail)
    if not matches:
        return None
    try:
        return StartupAbortReason(matches[-1])
    except ValueError:
        return None


def startup_os_error_token(error: SerialOpenOsError | None) -> str:
    """Render the serial-open OS error token appended to the exit line."""
    if error is None:
        return ""
    return f" [os_error={error.kind}:{error.code}]"


def parse_startup_os_error(detail: str) -> SerialOpenOsError | None:
    """Read the last serial-open OS error token from an exit detail."""
    matches = _OS_ERROR_RE.findall(detail)
    if not matches:
        return None
    kind, _, code = matches[-1].partition(":")
    if kind not in ("posix", "win32") or not re.fullmatch(r"-?[0-9]+", code):
        return None
    try:
        return make_serial_open_os_error(kind, int(code))
    except ValueError:
        return None

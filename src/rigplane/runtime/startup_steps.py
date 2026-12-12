"""Timed pre-ready startup-step records (MOR-5617).

A station runtime that never emits ``rigplane.runtime.started`` leaves the
supervisor guessing which pre-ready step blocked. This module is the one
shared helper that marks those steps: with startup-event output enabled,
:func:`startup_step` prints one structured event when a named step begins
and one when it ends, with the elapsed milliseconds on the end event.
The step that blocked is the last ``begin`` with no matching ``end`` in
the process output.

Stable event contract (Pro consumes these records from the process output;
do not rename the event or its fields without a coordinated change):

* ``type``: always ``"rigplane.startup.step"``.
* ``step``: one of :data:`StartupStepName` (closed set — every name has an
  emitter; add the emitter with the name, never the name alone).
* ``phase``: ``"begin"`` or ``"end"``. A begin carries ``elapsed_ms`` and
  ``outcome`` as ``null``.
* ``elapsed_ms``: milliseconds the step took, on ``end`` events only.
* ``outcome``: ``"ok"`` when the step finished, ``"error"`` when it raised
  (including cancellation), on ``end`` events only.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Literal

STARTUP_STEP_EVENT_TYPE = "rigplane.startup.step"
_startup_event_output: ContextVar[bool] = ContextVar(
    "startup_event_output", default=False
)

StartupStepName = Literal[
    "transport-open",
    "identity-probe",
    "initial-state",
    "web-bind",
    "audio-bridge",
]

StartupStepPhase = Literal["begin", "end"]

StartupStepOutcome = Literal["ok", "error"]

__all__ = [
    "STARTUP_STEP_EVENT_TYPE",
    "StartupStepEvent",
    "StartupStepName",
    "StartupStepOutcome",
    "StartupStepPhase",
    "startup_event_output",
    "startup_step",
]


@dataclass(frozen=True)
class StartupStepEvent:
    """One structured pre-ready startup-step record.

    Built by :func:`startup_step` and, when output is enabled, printed as
    a single JSON line on the process stdout event channel (see the module
    docstring for the stability contract; the same convention as
    ``WebServer.emit_startup_event``). Test fakes observe the contract
    through this type, never through re-guessed output text.
    """

    step: StartupStepName
    phase: StartupStepPhase
    elapsed_ms: float | None = None
    outcome: StartupStepOutcome | None = None
    type: str = STARTUP_STEP_EVENT_TYPE


@contextmanager
def startup_event_output(emit_startup_event: bool) -> Iterator[None]:
    """Scope step output to the resident's existing startup-event setting."""
    token = _startup_event_output.set(emit_startup_event)
    try:
        yield
    finally:
        _startup_event_output.reset(token)


def _emit(event: StartupStepEvent) -> None:
    if not _startup_event_output.get():
        return
    # The process-output event convention (the same one
    # ``WebServer.emit_startup_event`` uses): one flushed, unprefixed
    # JSON line on stdout. A ``logging`` record would gain the CLI
    # stderr handler's ``"%(asctime)s %(levelname)s %(message)s"``
    # prefix and break whole-line JSON parsing downstream.
    print(
        json.dumps(asdict(event), separators=(",", ":"), sort_keys=True),
        file=sys.stdout,
        flush=True,
    )


@contextmanager
def startup_step(
    step: StartupStepName,
    *,
    clock: Callable[[], float] | None = None,
) -> Iterator[None]:
    """Emit one timed startup-step record around the wrapped block.

    When startup-event output is enabled, prints the ``begin`` event on
    entry and the ``end`` event (with ``elapsed_ms`` and ``outcome``) on
    exit, then re-raises any exception unchanged. ``clock`` injects time
    (defaults to :func:`time.monotonic`); tests pass the repo virtual clock or a
    :class:`~rigplane.testing.timing.ManualClock`, never a
    process-wide patch.
    """
    now = time.monotonic if clock is None else clock
    start = now()
    _emit(StartupStepEvent(step=step, phase="begin"))
    try:
        yield
    except BaseException:
        _emit(
            StartupStepEvent(
                step=step,
                phase="end",
                elapsed_ms=round((now() - start) * 1000.0, 3),
                outcome="error",
            )
        )
        raise
    _emit(
        StartupStepEvent(
            step=step,
            phase="end",
            elapsed_ms=round((now() - start) * 1000.0, 3),
            outcome="ok",
        )
    )

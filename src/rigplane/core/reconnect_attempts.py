"""Bounded record of what each reopen of a serial link observed (MOR-5664).

A serial radio's session can drop and be retried for minutes, and until now
neither the log nor the health facts said what any single retry saw. Both
production serial links — Yaesu CAT (``YaesuCatTransport.connect``) and Icom
CI-V (``SerialCivLink.connect``) — open their port through
:meth:`ReconnectAttemptLog.open`, which records an open only after the link's
first successful one: the device tried, ``opened`` or the closed class token
:mod:`rigplane.core.serial_open` gives a failed open, and the OS error class
behind it. A retry that was skipped opened nothing and is not an attempt; a
discovery or probe open has no link and records nothing either.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, Protocol, TypedDict, runtime_checkable

from .serial_open import SerialOpenOsError, serial_open_details

__all__ = [
    "MAX_RECONNECT_ATTEMPTS",
    "ReconnectAttempt",
    "ReconnectAttemptListener",
    "ReconnectAttemptLog",
    "ReconnectAttemptRow",
    "ReconnectAttemptsCapable",
    "SerialOpenOsErrorRow",
]

logger = logging.getLogger(__name__)

#: Bounded history: at the ~10 s steady-state retry cadence this covers
#: the last five minutes of one episode without growing without limit.
MAX_RECONNECT_ATTEMPTS = 32

_OPENED = "opened"


class SerialOpenOsErrorRow(TypedDict):
    """The OS error behind a failed open, as the wire carries it."""

    kind: Literal["posix", "win32"]
    code: int
    name: str | None


class ReconnectAttemptRow(TypedDict):
    """One reopen of a serial link as the wire carries it.

    A ``radioHealth.reconnectAttempts`` entry: plain data with no pydantic
    in it, which the web server serves as it is. The public schema
    ``rigplane.web.state_schema.ReconnectAttemptPublic`` is a dev-only
    dependency and stays on the test bench, where
    ``tests/test_reconnect_attempts.py`` checks it against this row.
    ``osError`` is present only when the record has an OS error.
    """

    attempt: int
    atMs: int
    device: str
    open: str
    osError: NotRequired[SerialOpenOsErrorRow]


@dataclass(frozen=True)
class ReconnectAttempt:
    """One reopen of a serial link, shared across serial radios.

    ``open_result`` is ``"opened"`` or the closed class token of a failed
    open (``serial_not_found``, ``serial_busy``, ``serial_permission_denied``,
    ``serial_timeout``, ``serial_unknown``). ``os_error`` carries the
    observed OS error of a failed open when one was raised.
    """

    attempt: int
    at_epoch_ms: int
    device: str
    open_result: str
    os_error: SerialOpenOsError | None = None

    def wire_row(self) -> ReconnectAttemptRow:
        """The record as :class:`ReconnectAttemptRow`, its wire form."""
        row: ReconnectAttemptRow = {
            "attempt": self.attempt,
            "atMs": self.at_epoch_ms,
            "device": self.device,
            "open": self.open_result,
        }
        os_error = self.os_error
        if os_error is not None:
            row["osError"] = {
                "kind": os_error.kind,
                "code": os_error.code,
                "name": os_error.name,
            }
        return row


#: Told of one record as soon as it is kept (MOR-5847).
ReconnectAttemptListener = Callable[[ReconnectAttempt], None]


class ReconnectAttemptLog:
    """Bounded history of a link's reopens, written where the port is opened."""

    def __init__(self, *, limit: int = MAX_RECONNECT_ATTEMPTS) -> None:
        self._attempts: deque[ReconnectAttempt] = deque(maxlen=limit)
        self._listeners: list[ReconnectAttemptListener] = []
        self._total = 0
        self._ever_opened = False

    @property
    def attempts(self) -> tuple[ReconnectAttempt, ...]:
        """The retained records, oldest first."""
        return tuple(self._attempts)

    def subscribe(self, listener: ReconnectAttemptListener) -> Callable[[], None]:
        """Have *listener* told of every record from now on.

        The returned callable removes it. A listener runs on the loop that
        recorded the attempt, right after the record is kept. It only
        observes: what it raises is logged and cannot fail the open.
        """
        self._listeners.append(listener)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)

        return unsubscribe

    async def open(
        self, device: str, port_open: Awaitable[tuple[Any, Any]]
    ) -> tuple[Any, Any]:
        """Await *port_open* and record its outcome as a reopen, if one ran.

        Nothing is recorded until this link has opened once: the first
        connect is not a reconnect, whichever way it ends. Afterwards every
        open is one attempt, ``opened`` or classified by the error it
        raised. A cancelled open is not an outcome and is not recorded.
        """
        reopened = self._ever_opened
        try:
            reader, writer = await port_open
        except Exception as error:
            if reopened:
                diagnostic, os_error = serial_open_details(error)
                self._record(device, diagnostic.split(":", 1)[0], os_error)
            raise
        self._ever_opened = True
        if reopened:
            self._record(device, _OPENED, None)
        return reader, writer

    def _record(
        self, device: str, open_result: str, os_error: SerialOpenOsError | None
    ) -> None:
        self._total += 1
        attempt = ReconnectAttempt(
            attempt=self._total,
            at_epoch_ms=int(time.time() * 1000),
            device=device,
            open_result=open_result,
            os_error=os_error,
        )
        self._attempts.append(attempt)
        logger.info(
            "serial link: reopen attempt %d on %s: open=%s%s",
            attempt.attempt,
            device,
            open_result,
            (
                f" os_error={os_error.kind}/{os_error.code}/{os_error.name}"
                if os_error is not None
                else ""
            ),
        )
        for notify in tuple(self._listeners):
            try:
                notify(attempt)
            except Exception:
                logger.exception(
                    "serial link: a reopen-attempt listener failed on attempt %d",
                    attempt.attempt,
                )


@runtime_checkable
class ReconnectAttemptsCapable(Protocol):
    """Radio reports what each reopen of its serial link observed.

    A capability protocol like those in :mod:`rigplane.core.radio_protocol`,
    declared beside the record it returns. Both production serial links
    (Yaesu CAT and Icom CI-V) carry it; a radio without a serial link (LAN,
    rigctld) does not (MOR-5664).
    """

    def reconnect_attempts(self) -> tuple[ReconnectAttempt, ...]:
        """The retained reopen records, oldest first; empty before the
        link's first reopen."""
        ...

    def on_reconnect_attempt(
        self, listener: ReconnectAttemptListener
    ) -> Callable[[], None]:
        """Have *listener* told of every record as it is kept; the returned
        callable removes it."""
        ...

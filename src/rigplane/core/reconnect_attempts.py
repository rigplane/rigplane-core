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

import logging
import time
from collections import deque
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .serial_open import SerialOpenOsError, serial_open_details

__all__ = [
    "MAX_RECONNECT_ATTEMPTS",
    "ReconnectAttempt",
    "ReconnectAttemptLog",
    "ReconnectAttemptsCapable",
]

logger = logging.getLogger(__name__)

#: Bounded history: at the ~10 s steady-state retry cadence this covers
#: the last five minutes of one episode without growing without limit.
MAX_RECONNECT_ATTEMPTS = 32

_OPENED = "opened"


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


class ReconnectAttemptLog:
    """Bounded history of a link's reopens, written where the port is opened."""

    def __init__(self, *, limit: int = MAX_RECONNECT_ATTEMPTS) -> None:
        self._attempts: deque[ReconnectAttempt] = deque(maxlen=limit)
        self._total = 0
        self._ever_opened = False

    @property
    def attempts(self) -> tuple[ReconnectAttempt, ...]:
        """The retained records, oldest first."""
        return tuple(self._attempts)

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

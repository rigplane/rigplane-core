"""Bounded per-attempt serial reconnect bookkeeping (MOR-5664).

A serial radio's session can drop and be retried for minutes. Until now
neither the local log nor the health facts said what any single retry
observed. :class:`ReconnectAttemptLog` keeps one typed record per reconnect
attempt — the device path tried, the open result with the OS error class of
a failed open (see :mod:`rigplane.core.serial_open`), the probe result, the
1-based attempt number and the wall-clock time — in a bounded deque shared
by every serial-family poller. The web health payload serves
:meth:`ReconnectAttemptLog.snapshot` verbatim; receivers tolerate unknown
values and drop malformed entries.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal

from .serial_open import SerialOpenOsError, serial_open_details

__all__ = ["ReconnectAttempt", "ReconnectAttemptLog"]

#: What the post-open probe observed. ``None`` when the open itself failed
#: or nothing was probed yet.
ReconnectProbe = Literal["answered", "silent", "refused"]

#: Bounded history: at the ~10 s steady-state retry cadence this covers
#: the last five minutes of one episode without growing without limit.
MAX_RECONNECT_ATTEMPTS = 32

_OPENED = "opened"


@dataclass(frozen=True)
class ReconnectAttempt:
    """One serial reconnect attempt, shared across serial radios.

    ``open_result`` is ``"opened"`` or the closed class token of a failed
    open (``serial_not_found``, ``serial_busy``, ``serial_permission_denied``,
    ``serial_timeout``, ``serial_unknown``). ``os_error`` carries the
    observed OS error of a failed open when one was chained.
    """

    attempt: int
    at_epoch_ms: int
    device: str | None
    open_result: str
    os_error: SerialOpenOsError | None = None
    probe: ReconnectProbe | None = None

    def as_payload(self) -> dict[str, Any]:
        """Wire shape for the health facts; receivers tolerate new keys."""
        payload: dict[str, Any] = {
            "attempt": self.attempt,
            "atMs": self.at_epoch_ms,
            "device": self.device,
            "open": self.open_result,
            "probe": self.probe,
        }
        if self.os_error is not None:
            payload["osError"] = {
                "kind": self.os_error.kind,
                "code": self.os_error.code,
                "name": self.os_error.name,
            }
        return payload


class ReconnectAttemptLog:
    """Bounded history of reconnect attempts, one record per attempt."""

    def __init__(self, *, limit: int = MAX_RECONNECT_ATTEMPTS) -> None:
        self._attempts: deque[ReconnectAttempt] = deque(maxlen=limit)
        self._total = 0

    def __len__(self) -> int:
        return len(self._attempts)

    def __iter__(self) -> Iterator[ReconnectAttempt]:
        return iter(self._attempts)

    @property
    def total(self) -> int:
        """Attempts recorded over the log's lifetime (beyond the deque)."""
        return self._total

    @property
    def latest(self) -> ReconnectAttempt | None:
        return self._attempts[-1] if self._attempts else None

    def record_opened(
        self, *, device: str | None, probe: ReconnectProbe | None
    ) -> ReconnectAttempt:
        """Record an attempt whose port opened; *probe* is what answered."""
        return self._record(
            device=device, open_result=_OPENED, os_error=None, probe=probe
        )

    def record_open_failure(
        self, *, device: str | None, error: BaseException
    ) -> ReconnectAttempt:
        """Record an attempt whose open failed; classify *error* by OS class."""
        diagnostic, os_error = serial_open_details(error)
        open_class = diagnostic.split(":", 1)[0]
        return self._record(
            device=device, open_result=open_class, os_error=os_error, probe=None
        )

    def _record(
        self,
        *,
        device: str | None,
        open_result: str,
        os_error: SerialOpenOsError | None,
        probe: ReconnectProbe | None,
    ) -> ReconnectAttempt:
        self._total += 1
        attempt = ReconnectAttempt(
            attempt=self._total,
            at_epoch_ms=int(time.time() * 1000),
            device=device,
            open_result=open_result,
            os_error=os_error,
            probe=probe,
        )
        self._attempts.append(attempt)
        return attempt

    def snapshot(self) -> list[dict[str, Any]]:
        """The retained attempts as wire dicts, oldest first."""
        return [attempt.as_payload() for attempt in self._attempts]

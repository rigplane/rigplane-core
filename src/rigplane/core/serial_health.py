"""Control-link reply evidence and serial I/O failure tracking."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)

serial_poll_timeouts_count: ContextVar[bool] = ContextVar(
    "serial_poll_timeouts_count", default=True
)


@contextmanager
def serial_poll_timeout_evidence(*, counts_for_link: bool) -> Iterator[None]:
    """Carry a poll's timeout policy through its task's nested reads."""
    token = serial_poll_timeouts_count.set(
        counts_for_link and serial_poll_timeouts_count.get()
    )
    try:
        yield
    finally:
        serial_poll_timeouts_count.reset(token)


class SerialResponse(bytes):
    """Serial bytes carrying deferred, session-bound recovery credit."""

    record_response: Callable[[], None]
    #: Called with the monotonic time and the answer window when the bytes
    #: are a refusal (``SerialLinkHealth.record_refusal``).
    record_refusal: Callable[[float, float], None]

    def __new__(
        cls,
        data: bytes,
        record_response: Callable[[], None],
        record_refusal: Callable[[float, float], None],
    ) -> SerialResponse:
        response = super().__new__(cls, data)
        response.record_response = record_response
        response.record_refusal = record_refusal
        return response


class SerialLinkHealth:
    """Reply evidence shared across transports, with serial poll tracking."""

    TIMEOUT_THRESHOLD = 3

    def __init__(self) -> None:
        self.io_failed = False
        self.generation = 0
        self.no_reply = False
        self.response_count = 0
        self.last_reply_monotonic: float | None = None
        self.consecutive_timeouts = 0
        self.silence_started: float | None = None
        self.no_reply_note = ""
        self.refusing = False
        self._refusals = 0
        self._refused_since: float | None = None

    @property
    def link_alive(self) -> bool:
        """The port works and something answers on it, refusals included."""
        return not self.io_failed and not self.no_reply

    @property
    def responding(self) -> bool:
        """The radio answers; one that refuses every request does not."""
        return self.link_alive and not self.refusing

    @staticmethod
    def silence_limit_s(answer_window: float, watchdog_interval: float) -> float:
        return 2.0 * answer_window + watchdog_interval

    def reset_poll_evidence(self) -> None:
        self.consecutive_timeouts = 0
        self.silence_started = None

    def observe_poll(
        self,
        *,
        now: float,
        pending: bool,
        timeout_delta: int = 0,
        received: bool = False,
        answer_window: float,
        watchdog_interval: float,
        timeout_threshold: int = TIMEOUT_THRESHOLD,
    ) -> bool:
        """Apply the serial timeout/outstanding-poll rule (MOR-2861)."""
        if received:
            self.reset_poll_evidence()
        else:
            self.consecutive_timeouts += timeout_delta
            if pending and self.silence_started is None:
                self.silence_started = now
            elif not pending and timeout_delta == 0:
                self.silence_started = None
        crossed = False
        if self.consecutive_timeouts >= timeout_threshold:
            self.no_reply_note = (
                f"{self.consecutive_timeouts} consecutive command timeout(s) "
                "with no response"
            )
            crossed = True
        if self.silence_started is not None:
            elapsed = now - self.silence_started
            limit_s = self.silence_limit_s(answer_window, watchdog_interval)
            if elapsed >= limit_s:
                self.no_reply_note = (
                    "polls outstanding and no qualified radio reply for "
                    f"{elapsed:.1f}s (silence limit {limit_s:.1f}s)"
                )
                crossed = True
        if crossed and not self.no_reply:
            self.generation += 1
            self.no_reply = True
            self.end_refusals()
        return crossed

    def record_failure(self) -> None:
        self.generation += 1
        self.io_failed = True

    def record_reply(self, now: float) -> None:
        """Credit a protocol reply independently of serial poll recovery."""
        self.last_reply_monotonic = now

    def record_response(self) -> None:
        self.response_count += 1
        self.io_failed = False
        self.no_reply = False
        self.reset_poll_evidence()
        if self.refusing:
            logger.info("radio answers again after refusing every request")
        self.end_refusals()

    def record_refusal(self, now: float, answer_window: float) -> None:
        """A refusal proves the link, not the radio (MOR-5777).

        A radio switched off by its button can keep its USB port and refuse
        every request. ``refusing`` latches once every request of a whole
        silence limit, ``TIMEOUT_THRESHOLD`` of them at least, was refused
        with no answer in between. A radio that was already not responding
        stays so: a refusal repairs the link facts only.
        """
        if self._refused_since is None:
            self._refused_since = now
        self._refusals += 1
        refused_for = now - self._refused_since
        if not self.refusing and (
            not self.link_alive
            or (
                self._refusals >= self.TIMEOUT_THRESHOLD
                and refused_for >= self.silence_limit_s(answer_window, 0.0)
            )
        ):
            self.refusing = True
            logger.warning(
                "radio refuses every request (%d refusal(s) in %.1fs, no answer); "
                "it looks switched off, the port stays open",
                self._refusals,
                refused_for,
            )
        self.io_failed = False
        self.no_reply = False
        self.reset_poll_evidence()

    def end_refusals(self) -> None:
        """Something other than a refusal arrived, or the evidence is void."""
        self.refusing = False
        self._refusals = 0
        self._refused_since = None

    def end_session(self) -> None:
        self.generation += 1
        self.io_failed = False
        self.no_reply = False
        self.reset_poll_evidence()
        self.end_refusals()
        self.no_reply_note = ""

    def record_open(self) -> None:
        """Fence deferred replies while preserving failure and silence evidence."""
        self.generation += 1

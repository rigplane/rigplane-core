"""Yaesu CAT serial transport — bulletproof async line protocol.

Architecture
~~~~~~~~~~~~
All serial I/O is serialized through a single exchange gate.  Every public
method (``write``, ``query``) acquires the gate before touching the wire.

Design principles (learned from production):

1. **No fire-and-forget.**  Even SET commands may trigger echo or auto-info
   responses.  ``write()`` always drains them before releasing the lock.

2. **Prefix-based response matching.**  ``query()`` pairs a reply with
   the whole request body and skips stale lines (a late reply to another
   query, unsolicited auto-info) that match none of the expected
   prefixes.

3. **``?;`` = hard error.**  Radio returns ``?;`` for unrecognized commands.
   Detected in ``query()``. In ``write()`` (MOR-2103), detected only for a
   ``?;`` that arrives among the first ``_DRAIN_MAX_LINES`` post-write
   lines and within ``_DRAIN_TIMEOUT`` of the read that would see it — one
   that arrives after the drain has already gone quiet, or as the line
   behind ``_DRAIN_MAX_LINES`` or more auto-info lines, drains unread and
   is not detected. Such a ``?;`` is read by the next ``query()``
   (MOR-5649): radios answer in order, so while a SET written before the
   read has no answer yet, a ``?;`` may be that SET's and not the read's.
   The release readback (``ExchangeTier.FORCE_RELEASE``) takes at most one
   ``?;`` per such SET and reads on within what is left of its own
   timeout; it raises ``CatCommandRejected`` as before once a ``?;`` comes
   with no such SET left, or when nothing follows the one it took. Every
   other read is refused at once, as before: waiting there would hold the
   exchange gate, and a release queued behind it would go out later.

4. **Health tracking.**  Consecutive errors trigger automatic reconnect.
   Stats (queries, writes, errors, reconnects) available for diagnostics.

5. **Graceful degradation.**  Timeout / disconnect errors are caught and
   surfaced cleanly; the transport can be re-opened after failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any

from ...core._optional_deps import _require_pyserial_asyncio
from ...core.priority_exchange import ExchangeTier, PriorityExchangeGate
from ...core.reconnect_attempts import (
    ReconnectAttempt,
    ReconnectAttemptListener,
    ReconnectAttemptLog,
)
from ...core.serial_health import SerialLinkHealth, serial_poll_timeouts_count
from ...core.serial_open import (
    SerialOpenOsError,
    open_serial_port,
    serial_open_os_error,
)

__all__ = [
    "YaesuCatTransport",
    "CatTransportError",
    "CatTimeoutError",
    "CatCommandRejected",
    "CatGarbledFrameError",
]

logger = logging.getLogger(__name__)

_DEPENDENCY_HINT = (
    "Yaesu CAT serial backend requires optional dependencies pyserial and "
    "pyserial-asyncio. Install with: pip install rigplane[serial]"
)

# ── Defaults ──────────────────────────────────────────────────────────
_DEFAULT_TIMEOUT = 1.0  # Read timeout for queries (seconds)
_DRAIN_TIMEOUT = 0.03  # Wait for echo/auto-info after write
_DRAIN_MAX_LINES = 4  # Max lines to drain after a write
_QUERY_MAX_ATTEMPTS = 6  # Max readline attempts per query
_RECONNECT_AFTER_ERRORS = 5  # Consecutive errors before auto-reconnect
_RECONNECT_COOLDOWN = 2.0  # Min seconds between reconnect attempts


# ── Exceptions ────────────────────────────────────────────────────────


class CatTransportError(Exception):
    """Base error for CAT transport failures."""

    serial_open_os_error: SerialOpenOsError | None = None


class CatTimeoutError(CatTransportError):
    """Raised when read operation times out.

    ``command`` is the CAT command the radio never answered, verbatim
    (``CatCommandRejected``'s own ``command`` idiom), for callers that
    count unanswered reads (MOR-2757) rather than only logging them.
    """

    def __init__(self, message: str, *, command: str = "") -> None:
        super().__init__(message)
        self.command = command


class CatCommandRejected(CatTransportError):
    """Raised when radio returns ``?;`` (command not recognized).

    ``command`` is the CAT command the radio refused, verbatim, for callers
    that report the refusal rather than only logging it.
    """

    def __init__(self, message: str, *, command: str = "") -> None:
        super().__init__(message)
        self.command = command


class CatGarbledFrameError(CatTransportError):
    """Raised for a ``;``-terminated line carrying a byte outside 0x20-0x7E.

    Link noise, not an answer: corruption that leaves the prefix ``query()``
    matches on intact would otherwise reach the parser, where it is
    indistinguishable from a clean frame of the wrong shape.
    """


# ── Stats ─────────────────────────────────────────────────────────────


@dataclass
class TransportStats:
    """Diagnostic counters for the transport layer."""

    queries: int = 0
    writes: int = 0
    errors: int = 0
    timeouts: int = 0
    reconnects: int = 0
    reconnect_episodes: int = 0
    stale_lines_skipped: int = 0
    bytes_flushed: int = 0
    last_error: str = ""
    _consecutive_errors: int = field(default=0, repr=False)
    _consecutive_rejections: int = field(default=0, repr=False)
    _reconnect_episode_counted: bool = field(default=False, repr=False)

    def record_success(self) -> None:
        """A radio exchange completed: reset the error streak and close the
        loss episode, so the next reconnect opens a new episode."""
        self.record_port_open()
        self._reconnect_episode_counted = False

    def record_port_open(self) -> None:
        """The port opened with no radio evidence yet: reset the error
        streak (the reconnect threshold depends on it) but leave the loss
        episode open — only a successful exchange closes it."""
        self._consecutive_errors = 0
        self._consecutive_rejections = 0

    def record_reconnect_attempt(self) -> None:
        """Count one reconnect attempt; the first attempt of a loss episode
        also opens the episode. A successful exchange (``record_success``)
        closes it, so retries inside one episode never recount."""
        self.reconnects += 1
        if not self._reconnect_episode_counted:
            self._reconnect_episode_counted = True
            self.reconnect_episodes += 1

    def record_error(self, msg: str) -> None:
        self.errors += 1
        self._consecutive_errors += 1
        self.last_error = msg

    def record_rejection(self, msg: str) -> None:
        """An error of the exchange, not of the link: the radio said ``?;``."""
        self.record_error(msg)
        self._consecutive_rejections += 1

    @property
    def consecutive_errors(self) -> int:
        return self._consecutive_errors

    @property
    def consecutive_link_errors(self) -> int:
        """The error streak without refusals: a reopen cannot cure those."""
        return self._consecutive_errors - self._consecutive_rejections


# ── Transport ─────────────────────────────────────────────────────────


class CatQueryResponse(str):
    """A normal CAT reply retaining the currency of its wire exchange."""

    is_current: Callable[[], bool]
    record_response: Callable[[], None]

    def __new__(
        cls,
        response: str,
        is_current: Callable[[], bool],
        record_response: Callable[[], None],
    ) -> CatQueryResponse:
        reply = super().__new__(cls, response)
        reply.is_current = is_current
        reply.record_response = record_response
        return reply


class YaesuCatTransport:
    """Async serial transport for Yaesu CAT protocol.

    All public methods are safe to call concurrently — the internal gate
    guarantees strict serialization of serial I/O.

    Usage::

        async with YaesuCatTransport(device="/dev/ttyUSB0") as t:
            freq = await t.query("FA;")
            await t.write("FA014074000;")
    """

    def __init__(
        self,
        *,
        device: str,
        baudrate: int = 38400,
        timeout: float = _DEFAULT_TIMEOUT,
        echo_suppression: bool = True,
        debug_logging: bool = False,
        reply_heads: Collection[str] | None = None,
        on_link_retired: Callable[[], None] | None = None,
    ) -> None:
        self._device = device
        self._baudrate = baudrate
        self._timeout = timeout
        # MOR-5664: what each reopen of this port observed.
        self._reconnect_attempts = ReconnectAttemptLog()
        self._echo_suppression = echo_suppression
        self._debug_logging = debug_logging
        self._on_link_retired = on_link_retired
        # MOR-3677: the reply-line vocabulary the radio's profile declares
        # (the literal heads of its parse templates). A head that is a
        # prefix of a request body widens that query's pairing — the one
        # recorded shape where a data reply does not restate the request's
        # selector (FTX-1 ``SM1;`` is answered ``SM0…``).
        self._reply_heads: frozenset[str] = (
            frozenset(reply_heads) if reply_heads else frozenset()
        )

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self.serial_open_os_error: SerialOpenOsError | None = None
        self._connected = False
        self._link_health = SerialLinkHealth()
        self._exchange_gate = PriorityExchangeGate()
        self._stats = TransportStats()
        self._last_reconnect: float = 0.0
        self._silent_reopen_generation: int | None = None
        self._capture_provider_generation: Callable[[], int] | None = None
        self._last_valid_frame_monotonic: float | None = None
        # MOR-5649: SETs ``write()`` accepted with silence since the last read
        # went out. Each may still answer ``?;`` late, so a read takes at most
        # one ``?;`` per unsettled SET for an earlier SET's refusal.
        self._unsettled_sets = 0

    def bind_provider_generation(self, capture: Callable[[], int]) -> None:
        self._capture_provider_generation = capture

    # ── Properties ────────────────────────────────────────────────────

    @property
    def connected(self) -> bool:
        return self.io_available and self._link_health.link_alive

    @property
    def responding(self) -> bool:
        return self._link_health.responding

    @property
    def no_reply(self) -> bool:
        return self._link_health.no_reply

    @property
    def refusing(self) -> bool:
        return self._link_health.refusing

    @property
    def io_available(self) -> bool:
        """An open stream can carry recovery reads and safety releases."""
        return self._connected

    @property
    def baudrate(self) -> int:
        """The baud the port runs at (or opens at next, while closed)."""
        return self._baudrate

    @property
    def last_valid_frame_monotonic(self) -> float | None:
        return self._last_valid_frame_monotonic

    @last_valid_frame_monotonic.setter
    def last_valid_frame_monotonic(self, stamp: float | None) -> None:
        self._last_valid_frame_monotonic = stamp
        if stamp is None:
            self._link_health.last_reply_monotonic = None

    @property
    def last_reply_monotonic(self) -> float | None:
        return self._link_health.last_reply_monotonic

    @property
    def timeout(self) -> float:
        """Per-attempt read timeout for queries (seconds)."""
        return self._timeout

    @property
    def stats(self) -> TransportStats:
        """Read-only access to diagnostic counters."""
        return self._stats

    def reconnect_attempts(self) -> tuple[ReconnectAttempt, ...]:
        """Every open after this port's first successful one (MOR-5664)."""
        return self._reconnect_attempts.attempts

    def on_reconnect_attempt(
        self, listener: ReconnectAttemptListener
    ) -> Callable[[], None]:
        """Told of each record of :meth:`reconnect_attempts` as it is kept."""
        return self._reconnect_attempts.subscribe(listener)

    # ── Connection lifecycle ──────────────────────────────────────────

    async def connect(self) -> None:
        """Open serial connection."""
        if self._connected:
            if not self._link_health.io_failed:
                return
            await self.close()
        self.last_valid_frame_monotonic = None

        try:
            _require_pyserial_asyncio()
        except ImportError as exc:
            self.serial_open_os_error = None
            raise CatTransportError(_DEPENDENCY_HINT) from exc

        logger.info(
            "Opening CAT serial port: %s @ %d baud", self._device, self._baudrate
        )

        try:
            self._reader, self._writer = await self._reconnect_attempts.open(
                self._device,
                open_serial_port(
                    self._device,
                    baudrate=self._baudrate,
                    bytesize=8,
                    parity="N",
                    stopbits=1,
                ),
            )
            self.serial_open_os_error = None
            self._connected = True
            self._link_health.record_open()
            self._stats.record_port_open()
            logger.info("CAT serial port opened: %s", self._device)
        except Exception as exc:
            failure = CatTransportError(
                f"Failed to open serial port {self._device}: {exc}"
            )
            self.serial_open_os_error = failure.serial_open_os_error = (
                serial_open_os_error(exc)
            )
            raise failure from exc

    def set_baudrate(self, baudrate: int) -> bool:
        """Retune the open port to *baudrate* without reopening it (MOR-4207).

        The connect-time baud search (``discovery.sweep_serial_bauds``) asks
        the radio at each rate of its connect order on one open port, the
        way ``SerialCivLink.set_baudrate`` does for CI-V. A closed transport
        just remembers the rate for its next open. Returns ``False`` and
        keeps the old rate when the writer exposes no pyserial object or the
        port refuses the rate. On a successful retune the OS/driver input
        buffer is discarded as well: ``flush_rx`` clears only the asyncio
        reader buffer, and a late reply sent at the old rate must not be
        read at the new one (MOR-4216).
        """
        if baudrate <= 0:
            raise ValueError("baudrate must be > 0")
        if not self._connected:
            self._baudrate = baudrate
            return True
        port = getattr(getattr(self._writer, "transport", None), "serial", None)
        if port is None:
            return False
        try:
            port.baudrate = baudrate
        except Exception:
            logger.warning(
                "CAT: %s refused baud %d; keeping %d",
                self._device,
                baudrate,
                self._baudrate,
                exc_info=True,
            )
            with contextlib.suppress(Exception):
                port.baudrate = self._baudrate  # roll the refused rate back
            return False
        self._baudrate = baudrate
        with contextlib.suppress(Exception):
            port.reset_input_buffer()
        return True

    async def close(self) -> None:
        """Close serial connection gracefully."""
        self.last_valid_frame_monotonic = None
        self._unsettled_sets = 0  # closed: every SET settled, a reopen starts afresh
        if not self._connected:
            return

        logger.info("Closing CAT serial port: %s", self._device)
        self._connected = False
        if self._on_link_retired is not None:
            self._on_link_retired()

        if self._writer:
            try:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(), timeout=2.0)
            except Exception:
                pass  # Best-effort close

        self._reader = None
        self._writer = None
        logger.info("CAT serial port closed: %s", self._device)

    async def reconnect(self) -> None:
        """Close and re-open the serial port (with cooldown)."""
        now = time.monotonic()
        if self._reconnect_on_cooldown(now):
            logger.debug("CAT: reconnect cooldown, skipping")
            return

        self._last_reconnect = now
        self._stats.record_reconnect_attempt()
        logger.warning(
            "CAT: reconnecting serial port (consecutive errors: %d)",
            self._stats.consecutive_errors,
        )

        await self.close()
        await asyncio.sleep(0.5)  # Let OS release the port
        await self.connect()
        if self._link_health.no_reply:
            # Keep polling this open stream until a reply or a new I/O fault.
            self._silent_reopen_generation = self._link_health.generation

    def end_reconnect_cooldown(self) -> None:
        self._last_reconnect = float("-inf")

    def _reconnect_on_cooldown(self, now: float) -> bool:
        return now - self._last_reconnect < _RECONNECT_COOLDOWN

    # ── Low-level I/O (caller MUST hold the exchange gate) ───────────

    def _check_connected(self) -> None:
        if not self._connected or not self._writer or not self._reader:
            raise CatTransportError("Transport not connected")

    async def _raw_write(
        self,
        command: str,
        *,
        is_current: Callable[[], bool] | None = None,
        on_committed: Callable[[], None] | None = None,
    ) -> None:
        """Send raw bytes to serial port.

        *on_committed* runs once the final currency check has passed and the
        writer has accepted the bytes, before ``drain()`` and with no await
        in between, so its effect happens only for a write that went out: a
        writer that refuses the bytes leaves it unrun (MOR-3678).
        """
        self._check_connected()
        assert self._writer is not None  # for type checker

        if not command.endswith(";"):
            command += ";"

        if self._debug_logging:
            logger.debug("CAT TX: %r", command)

        encoded = command.encode("ascii")
        self._require_write_currency(is_current)
        writer = self._writer
        try:
            writer.write(encoded)
            if on_committed is not None:
                on_committed()
            await writer.drain()
        except Exception as exc:
            if self._writer is writer:
                self._link_health.record_failure()
            self._stats.record_error(f"write failed: {exc}")
            raise CatTransportError(f"Write failed: {exc}") from exc

    async def readline(self, *, timeout: float | None = None) -> str:
        """Read one semicolon-terminated line.

        .. note:: Caller must hold the exchange gate when used internally.
           External callers should prefer ``query()`` which handles serialization.

        Returns the line with trailing ``;`` stripped.

        Raises:
            CatGarbledFrameError: If any byte of the line falls outside
                printable ASCII (0x20-0x7E).
            CatTimeoutError: If no ``;`` arrives within *timeout*.
            CatTransportError: On serial I/O failure.
        """
        self._check_connected()
        assert self._reader is not None  # for type checker

        if timeout is None:
            timeout = self._timeout

        reader = self._reader
        try:
            # Not ``wait_for``: 3.11's drops a cancel that meets a completed
            # read, and the poll loop outlives its stop (MOR-6664).
            async with asyncio.timeout(timeout):
                line_bytes = await reader.readuntil(b";")
            # Classify before decoding: a byte >= 0x80 would otherwise raise
            # UnicodeDecodeError and be caught below as CatTransportError.
            if any(byte < 0x20 or byte > 0x7E for byte in line_bytes):
                self._stats.record_error(f"garbled frame: {line_bytes!r}")
                raise CatGarbledFrameError(f"Garbled frame on the wire: {line_bytes!r}")
            line = line_bytes.decode("ascii").rstrip(";")
        except asyncio.TimeoutError as exc:
            self._stats.timeouts += 1
            raise CatTimeoutError(
                f"Read timeout ({timeout}s) waiting for ';' terminator"
            ) from exc
        except CatGarbledFrameError:
            raise
        except Exception as exc:
            if self._reader is reader:
                self._link_health.record_failure()
            self._stats.record_error(f"read failed: {exc}")
            raise CatTransportError(f"Read failed: {exc}") from exc

        if self._debug_logging:
            logger.debug("CAT RX: %r", line)

        return line

    async def flush_rx(self) -> int:
        """Discard any bytes sitting in the receive buffer.

        Only touches the asyncio StreamReader internal buffer — does NOT
        wait for new bytes from the OS.
        """
        if not self._reader:
            return 0
        buf = getattr(self._reader, "_buffer", None)
        if not buf:
            return 0
        discarded = len(buf)
        if discarded:
            self._stats.bytes_flushed += discarded
            if self._debug_logging:
                logger.debug("CAT: flushing %d stale bytes: %r", discarded, bytes(buf))
            buf.clear()
        return discarded

    async def _drain_responses(
        self,
        command: str,
        drain_timeout: float = _DRAIN_TIMEOUT,
        max_lines: int = _DRAIN_MAX_LINES,
    ) -> int:
        """Read and discard echo / auto-info lines until silence.

        Returns the number of lines drained.

        Raises:
            CatCommandRejected: If a drained line is ``?;`` (MOR-2103) — the
                radio rejected *command*. Silence within *drain_timeout* is
                the normal, healthy case (the ``CatTimeoutError`` branch
                below) and must never raise.
        """
        drained = 0
        for _ in range(max_lines):
            try:
                line = await self.readline(timeout=drain_timeout)
            except CatTimeoutError:
                break  # Silence — buffer is clean
            except CatGarbledFrameError:
                # Noise among the echo/auto-info being discarded anyway; it is
                # not this SET command's outcome. Pinned by
                # ``test_drained_garbled_line_after_a_write_is_discarded``.
                drained += 1
                self._stats.stale_lines_skipped += 1
                continue
            drained += 1
            if line == "?":
                self._stats.record_rejection(f"rejected: {command}")
                raise CatCommandRejected(
                    f"Radio rejected command {command!r} (returned '?;')",
                    command=command,
                )
            self._stats.stale_lines_skipped += 1
            if self._debug_logging:
                logger.debug("CAT: drained post-write line: %r", line)
        # Flush any partial bytes that didn't form a complete line
        await self.flush_rx()
        return drained

    def _maybe_reconnect_needed(self) -> bool:
        """Retry failed I/O, unanswered polls, or repeated exchange errors."""
        health = self._link_health
        return (
            health.io_failed
            or (health.no_reply and self._silent_reopen_generation != health.generation)
            or self._stats.consecutive_link_errors >= _RECONNECT_AFTER_ERRORS
        )

    # ── Public API (all acquire exchange gate) ────────────────────────

    def _record_refusal(self, answer_window: float) -> None:
        now = time.monotonic()
        self._link_health.record_reply(now)
        self._link_health.record_refusal(now, answer_window)

    def _capture_response_currency(self) -> Callable[[], bool]:
        writer = self._writer
        reconnects = self._stats.reconnects
        capture = self._capture_provider_generation
        generation = None if capture is None else capture()

        def response_is_current() -> bool:
            return (
                self.io_available
                and self._writer is writer
                and self._stats.reconnects == reconnects
                and self._capture_provider_generation is capture
                and (capture is None or capture() == generation)
            )

        return response_is_current

    async def write(
        self,
        command: str,
        *,
        is_current: Callable[[], bool] | None = None,
        tier: ExchangeTier = ExchangeTier.ORDINARY,
        on_committed: Callable[[], None] | None = None,
    ) -> None:
        """Send a SET command and drain echo / auto-info.

        Acquires the transport gate, flushes stale RX data, sends the
        command, then reads (and discards) any echo or auto-info the radio
        sends back.  The gate is only released once the wire is clean.

        Args:
            command: CAT command string (e.g. ``"MD0E;"``).
            on_committed: Runs once the final currency check has passed,
                just before the bytes go out (see :meth:`_raw_write`).

        Raises:
            CatCommandRejected: If the radio returns ``?;`` (MOR-2103).
            CatTransportError: On serial I/O failure.
        """
        async with self._exchange_gate.exchange(tier=tier):
            await self.flush_rx()
            response_is_current = self._capture_response_currency()
            self._require_write_currency(is_current)
            if on_committed is None:
                await self._raw_write(command, is_current=is_current)
            else:
                await self._raw_write(
                    command, is_current=is_current, on_committed=on_committed
                )
            self._stats.writes += 1
            try:
                drained = await self._drain_responses(command)
            except CatCommandRejected:
                if response_is_current():
                    self._record_refusal(self._timeout)
                raise
            self._stats.record_success()
            # Accepted with silence: a ``?;`` may still follow it (MOR-5649).
            self._unsettled_sets += 1
            if drained and self._debug_logging:
                logger.debug("CAT: drained %d line(s) after write %r", drained, command)

    async def query(
        self,
        command: str,
        *,
        timeout: float | None = None,
        expect_rejection: bool = False,
        is_current: Callable[[], bool] | None = None,
        tier: ExchangeTier = ExchangeTier.ORDINARY,
    ) -> str:
        """Send a GET command and return the matching response.

        Acquires the transport gate, flushes stale RX data, sends the
        command, then reads lines until one matches an expected prefix:
        the whole request body, widened by any profile-declared reply
        head that is a prefix of it (``reply_heads``). Echo lines and
        stale auto-info are silently skipped.

        Args:
            command: CAT command string (e.g. ``"FA;"``).
            timeout: Read timeout per attempt (default: instance timeout).
            expect_rejection: Still raise CatCommandRejected for ``?;``,
                but leave error counters and the failure streak unchanged.
                Other failures keep their normal accounting.
            is_current: Managed-exchange currency check (MOR-2862), honoured
                the same way :meth:`write` honours it — checked before the
                command bytes are sent.
            tier: Admission tier for the exchange gate. A managed
                confirming read rides its own write's tier so it is never
                queued behind ordinary polls.

        Returns:
            Response line (without trailing ``;``).

        Raises:
            CatCommandRejected: If radio returns ``?;`` for *command*. For a
                ``FORCE_RELEASE`` read, a ``?;`` that may still belong to a
                SET written before it is not taken for the read's: one per
                unsettled SET is read past, within the read's own timeout
                (MOR-5649).
            CatTimeoutError: If no matching response within timeout.
            CatTransportError: On serial I/O failure.
        """
        async with self._exchange_gate.exchange(tier=tier):
            await self.flush_rx()
            health_generation = self._link_health.generation
            response_is_current = self._capture_response_currency()

            def record_response() -> None:
                if (
                    response_is_current()
                    and self._link_health.generation == health_generation
                ):
                    self._link_health.record_response()

            await self._raw_write(command, is_current=is_current)
            self._stats.queries += 1
            # MOR-5649: the SETs written since the last read went out, each
            # of which may still answer ``?;`` late. This read settles them:
            # no later read takes a ``?;`` for one of them.
            unsettled_sets, self._unsettled_sets = self._unsettled_sets, 0

            # Expected reply prefixes (MOR-3677): a data reply starts with
            # the whole request body — "NA1;" is answered "NA11;", so the
            # late answer to the sibling MAIN query ("NA00;" for "NA1;")
            # is a stale line, not this query's answer. A profile-declared
            # reply head that is a prefix of the request widens the match:
            # get_s_meter_sub's "SM{receiver}…" template head is the data
            # that says "SM1;" is answered "SM0…" (the radio echoes the
            # side digit as 0).
            cmd_body = command.rstrip(";")
            expected_prefixes = {cmd_body}
            expected_prefixes.update(
                head for head in self._reply_heads if head and cmd_body.startswith(head)
            )

            if timeout is None:
                timeout = self._timeout

            def refused() -> CatCommandRejected:
                """This read's own ``?;``: accounted and raised as it always is."""
                if response_is_current():
                    if expect_rejection:
                        # ``?;`` is this read's normal answer (an empty
                        # memory), no evidence that the radio is off.
                        self._link_health.record_reply(time.monotonic())
                    else:
                        self._record_refusal(timeout)
                if not expect_rejection:
                    self._stats.record_rejection(f"rejected: {command}")
                return CatCommandRejected(
                    f"Radio rejected command {command!r} (returned '?;')",
                    command=command,
                )

            loop = asyncio.get_running_loop()
            read_started = loop.time()
            # MOR-5649: set once a ``?;`` was taken for an earlier SET. A read
            # that then ends in silence is refused, as it always was.
            taken_for_set = False
            # What is left of the read's timeout after such a ``?;``; None
            # while the next attempt gets the whole timeout.
            leftover: float | None = None
            for _attempt in range(_QUERY_MAX_ATTEMPTS):
                attempt_timeout = timeout if leftover is None else leftover
                leftover = None
                try:
                    response = await self.readline(timeout=attempt_timeout)
                except CatTimeoutError as exc:
                    if serial_poll_timeouts_count.get() and response_is_current():
                        self._link_health.observe_poll(
                            now=time.monotonic(),
                            pending=False,
                            timeout_delta=1,
                            answer_window=timeout,
                            watchdog_interval=0.0,
                        )
                    if taken_for_set:
                        # Nothing followed the ``?;`` taken for a SET: this
                        # read itself was refused.
                        raise refused() from exc
                    # Silence after *command* — name it, so a caller counting
                    # unanswered reads (MOR-2757) can name it back.
                    raise CatTimeoutError(str(exc), command=command) from exc

                # ── ?; = command rejected, or an earlier SET's late one ──
                if response == "?":
                    if unsettled_sets > 0 and tier is ExchangeTier.FORCE_RELEASE:
                        # A SET is silent when accepted, and its ``?;`` can
                        # outlive write()'s drain. Radios answer in order, so
                        # this may be that SET's refusal with this read's
                        # answer still behind it. Take it for one SET — never
                        # more than one per SET — and read on inside the
                        # timeout this read already has (MOR-5649).
                        unsettled_sets -= 1
                        taken_for_set = True
                        leftover = max(0.0, timeout - (loop.time() - read_started))
                        logger.info(
                            "CAT: '?' taken for a SET written before %r; "
                            "reading on for its answer",
                            command,
                        )
                        continue
                    raise refused()

                # ── Echo suppression ──
                if self._echo_suppression and response == cmd_body:
                    if self._debug_logging:
                        logger.debug("CAT: echo detected, reading next line")
                    continue

                # ── Auto-info suppression (prefix mismatch) ──
                if not any(response.startswith(prefix) for prefix in expected_prefixes):
                    self._stats.stale_lines_skipped += 1
                    logger.info(
                        "CAT: skipping stale %r (expected prefix %r)",
                        response,
                        cmd_body,
                    )
                    continue

                # ── Match! ──
                if response_is_current():
                    self._link_health.record_reply(time.monotonic())
                self._stats.record_success()
                return CatQueryResponse(response, response_is_current, record_response)

            # Exhausted all attempts
            self._stats.record_error(f"no match for {command}")
            raise CatTransportError(
                f"Query {command!r}: exhausted {_QUERY_MAX_ATTEMPTS} attempts, "
                "no matching response"
            )

    @staticmethod
    def _require_write_currency(is_current: Callable[[], bool] | None) -> None:
        if is_current is None:
            return
        try:
            current = is_current()
        except (Exception, asyncio.CancelledError) as exc:
            raise CatTransportError(
                "Managed Yaesu CAT write currency check failed."
            ) from exc
        if not current:
            raise CatTransportError("Managed Yaesu CAT write is no longer current.")

    # ── Context manager ───────────────────────────────────────────────

    async def __aenter__(self) -> YaesuCatTransport:
        await self.connect()
        return self

    async def __aexit__(
        self, exc_type: type | None, exc_val: BaseException | None, exc_tb: Any
    ) -> None:
        await self.close()

"""Slaved IQ source for the Xiegu UDP datagram protocol (MOR-4398)."""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from math import isfinite
from typing import Any, Callable

from rigplane.core._optional_deps import _require_numpy

from .types import IqBlock, IqSourceFacts, UdpIqSourceSpec

__all__ = ["XieguUdpIqSource", "encode_tune"]

logger = logging.getLogger(__name__)

_SOCKET_TIMEOUT_S = 0.05
_CLOSE_JOIN_TIMEOUT_S = 1.0
_DATAGRAMS_PER_BLOCK = 10


def encode_tune(hz: int) -> bytes:
    return struct.pack(">IHQ", 0xAA5555AA, 1, hz)


class XieguUdpIqSource:
    """Batch 10 datagrams (40 ms); guard VFO starts; no stop, radio streams on."""

    def __init__(
        self,
        spec: UdpIqSourceSpec,
        *,
        clock: Callable[[], float] = time.monotonic,
        start_grace_s: float = 0.5,
        start_settle_s: float = 0.5,
        stall_s: float = 2.0,
        resolver: Callable[[str], str] = socket.gethostbyname,
    ) -> None:
        _require_numpy()
        import numpy as np

        timings = (start_grace_s, start_settle_s, stall_s)
        if not all(isfinite(value) for value in timings):
            raise ValueError("timing values must be finite")
        if start_grace_s < 0 or start_settle_s < 0 or stall_s <= 0:
            raise ValueError("start_grace_s/start_settle_s must be >= 0; stall_s > 0")

        self._spec = spec
        self._peer_host: str | None = None
        self._np = np
        self._clock = clock
        self._resolver = resolver
        self._start_grace_s = float(start_grace_s)
        self._start_settle_s = float(start_settle_s)
        self._stall_s = float(stall_s)
        self._facts = IqSourceFacts(
            "slaved", spec.center_offset_hz, spec.usable_bandwidth_hz
        )
        self._block_period_s = (
            _DATAGRAMS_PER_BLOCK * spec.samples_per_datagram / spec.sample_rate_hz
        )

        self._lock = threading.Lock()
        self._center_freq = 0
        self._center_changed_s = 0.0
        self._callback: Callable[[IqBlock], None] | None = None
        self._callback_warned = False
        self._dropped_datagrams = 0

        self._is_open = False
        self._bound_receive_port: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._socket: socket.socket | None = None
        self._opened_at_s = 0.0
        self._last_valid_s: float | None = None
        self._next_tune_s = 0.0
        # Standalone callers supply a settled capture center. The controller
        # installs its RX interlock before opening a station-managed source.
        self._start_allowed_until: float | None = float("inf")

    def set_start_allowed_until(self, deadline_s: float | None) -> None:
        with self._lock:
            self._start_allowed_until = deadline_s

    @property
    def resolved_spec(self) -> UdpIqSourceSpec:
        return self._spec

    def open(self) -> None:
        with self._lock:
            if self._is_open:
                return
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.bind(("", self._spec.receive_port))
                sock.settimeout(_SOCKET_TIMEOUT_S)
            except OSError as exc:
                sock.close()
                raise OSError(
                    exc.errno, f"bind UDP receive port {self._spec.receive_port}: {exc}"
                ) from exc

            now = self._clock()
            self._socket = sock
            self._bound_receive_port = int(sock.getsockname()[1])
            self._peer_host = None
            self._opened_at_s = now
            self._last_valid_s = None
            self._next_tune_s = now + self._start_grace_s
            self._dropped_datagrams = 0
            self._stop = threading.Event()
            self._is_open = True
            thread = threading.Thread(
                target=self._reader_loop, args=(sock, self._stop), daemon=True
            )
            thread.name = "XieguUdpIqSource-reader"
            self._thread = thread
            try:
                thread.start()
            except BaseException:
                self._is_open = False
                self._bound_receive_port = None
                self._thread = None
                self._socket = None
                self._stop.set()
                sock.close()
                raise

    def close(self) -> None:
        with self._lock:
            self._is_open = False
            self._bound_receive_port = None
            self._center_freq = 0
            self._center_changed_s = self._clock()
            self._stop.set()
            sock = self._socket
            self._socket = None
            thread = self._thread
        if sock is not None:
            sock.close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_CLOSE_JOIN_TIMEOUT_S)
            if thread.is_alive():
                logger.error("UDP IQ reader thread did not stop within 1 s")
        with self._lock:
            if self._thread is thread:
                self._thread = None

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._is_open

    @property
    def bound_receive_port(self) -> int | None:
        """Port the receive socket actually bound; ``None`` while closed.

        With ``spec.receive_port = 0`` each :meth:`open` binds a fresh
        OS-picked port and updates this value.
        """
        with self._lock:
            return self._bound_receive_port

    @property
    def facts(self) -> IqSourceFacts:
        return self._facts

    def set_center_freq(self, hz: int) -> None:
        with self._lock:
            value = int(hz)
            if value != self._center_freq:
                self._center_freq = value
                self._center_changed_s = self._clock()

    @property
    def center_freq_hz(self) -> int:
        with self._lock:
            return self._center_freq

    def set_sample_rate(self, hz: int) -> None:
        if hz != self._spec.sample_rate_hz:
            raise ValueError(
                f"sample_rate_hz fixed at {self._spec.sample_rate_hz}: {hz}"
            )

    @property
    def sample_rate_hz(self) -> int:
        return self._spec.sample_rate_hz

    def set_gain(self, db: float | None) -> None:
        """Do nothing: this radio-LAN protocol has no gain control."""

    def frequency_range_hz(self) -> tuple[int, int]:
        return (self._spec.tune_min_hz, self._spec.tune_max_hz)

    def on_block(self, callback: Callable[[IqBlock], None] | None) -> None:
        with self._lock:
            self._callback = callback

    @property
    def dropped_datagrams(self) -> int:
        with self._lock:
            return self._dropped_datagrams

    @property
    def stalled(self) -> bool:
        with self._lock:
            if not self._is_open:
                return False
            last_valid = self._last_valid_s
            since = self._opened_at_s if last_valid is None else last_valid
        return self._clock() - since >= self._stall_s

    def _reader_loop(self, sock: socket.socket, stop: threading.Event) -> None:
        pending: list[Any] = []
        pending_center = 0
        pending_started_s = 0.0
        pending_overflow = False
        sample_count = self._spec.samples_per_datagram
        expected_size = sample_count * 4

        def flush() -> None:
            nonlocal pending, pending_overflow
            if not pending:
                return
            samples = pending[0] if len(pending) == 1 else self._np.concatenate(pending)
            block = IqBlock(
                samples,
                pending_center,
                self._spec.sample_rate_hz,
                pending_started_s,
                pending_overflow,
            )
            pending = []
            pending_overflow = False
            self._deliver(block)

        peer_host: str | None = None
        next_resolve_s: float | None = None
        next_receive_warning_s: float | None = None
        try:
            while not stop.is_set():
                now = self._clock()
                with self._lock:
                    silence_since = (
                        self._opened_at_s
                        if self._last_valid_s is None
                        else self._last_valid_s
                    )
                refresh_due = now - silence_since >= self._stall_s
                if (peer_host is None or refresh_due) and (
                    next_resolve_s is None or now >= next_resolve_s
                ):
                    peer_host = None
                    with self._lock:
                        if (
                            self._thread is not threading.current_thread()
                            or stop.is_set()
                        ):
                            return
                        self._peer_host = None
                    try:
                        resolved_host = self._resolver(self._spec.host)
                    except OSError as exc:
                        if not stop.is_set():
                            logger.warning("UDP IQ host resolution failed: %s", exc)
                    else:
                        with self._lock:
                            if (
                                self._thread is not threading.current_thread()
                                or stop.is_set()
                            ):
                                return
                            peer_host = resolved_host
                            self._peer_host = resolved_host
                    # MOR-4411: schedule the retry from when the lookup
                    # ENDED, not from when it started: a lookup slower than
                    # the stall left an already-expired deadline behind, the
                    # gate re-opened on every loop, and while datagrams kept
                    # arriving (a radio that changed address) the peer was
                    # dropped and re-resolved endlessly — the restart tune
                    # stayed suppressed and the stream never came back.
                    next_resolve_s = self._clock() + self._stall_s
                try:
                    payload, address = sock.recvfrom(65535)
                except TimeoutError:
                    pass
                except OSError as exc:
                    if stop.is_set():
                        break
                    now = self._clock()
                    if next_receive_warning_s is None or now >= next_receive_warning_s:
                        logger.warning("UDP IQ receive failed: %s", exc)
                        next_receive_warning_s = now + self._stall_s
                    stop.wait(_SOCKET_TIMEOUT_S)
                else:
                    now = self._clock()
                    if peer_host is None:
                        with self._lock:
                            self._dropped_datagrams += 1
                    elif address[0] != peer_host:
                        with self._lock:
                            self._dropped_datagrams += 1
                    elif len(payload) != expected_size:
                        with self._lock:
                            self._dropped_datagrams += 1
                        flush()
                        pending_overflow = True
                    else:
                        with self._lock:
                            previous_valid = self._last_valid_s
                            self._last_valid_s = now
                            center = self._center_freq
                        if (
                            previous_valid is not None
                            and now - previous_valid >= self._stall_s
                        ):
                            flush()
                            pending_overflow = True
                        if pending and center != pending_center:
                            flush()
                        if center == 0:
                            pending_overflow = True
                        else:
                            pairs = (
                                self._np.frombuffer(payload, dtype="<i2")
                                .astype(self._np.float32)
                                .reshape(-1, 2)
                            )
                            samples = self._np.empty(
                                sample_count, dtype=self._np.complex64
                            )
                            samples.real = pairs[:, 0]
                            samples.imag = pairs[:, 1]
                            samples *= self._np.float32(1 / 32768)
                            if not pending:
                                pending_center = center
                                pending_started_s = now
                            pending.append(samples)
                            if len(pending) >= _DATAGRAMS_PER_BLOCK:
                                flush()

                now = self._clock()
                if pending and now - pending_started_s >= self._block_period_s:
                    flush()
                with self._lock:
                    silence_since = (
                        self._opened_at_s
                        if self._last_valid_s is None
                        else self._last_valid_s
                    )
                if peer_host is not None and not (
                    now - silence_since >= self._stall_s
                    and next_resolve_s is not None
                    and now >= next_resolve_s
                ):
                    self._maybe_start(now)
        except OSError as exc:
            if not stop.is_set():
                logger.warning("UDP IQ reader failed: %s", exc)
        finally:
            current_thread = threading.current_thread()
            with self._lock:
                if self._thread is current_thread and self._socket is sock:
                    self._is_open = False
                    self._bound_receive_port = None
                    self._center_freq = 0
                    self._center_changed_s = self._clock()
                    self._peer_host = None
                    self._socket = None
            sock.close()

    def _maybe_start(self, now: float) -> None:
        with self._lock:
            if self._thread is not threading.current_thread():
                return
            if (
                not self._is_open
                or self._start_allowed_until is None
                or self._clock() >= self._start_allowed_until
                or self._center_freq == 0
                or now < self._next_tune_s
            ):
                return
            last_valid = self._last_valid_s
            silence_since = self._opened_at_s if last_valid is None else last_valid
            silence_s = self._start_grace_s if last_valid is None else self._stall_s
            if now - silence_since < silence_s:
                return
            if now - self._center_changed_s < self._start_settle_s:
                return
            vfo_hz = self._center_freq - self._spec.center_offset_hz
            if not self._spec.tune_min_hz <= vfo_hz <= self._spec.tune_max_hz:
                return
            sock = self._socket
            peer_host = self._peer_host
            if sock is None or peer_host is None:
                return
            self._next_tune_s = now + self._stall_s
            try:
                # Keep the lock through sendto so a centre update cannot make
                # this VFO-write stale between the snapshot and the wire.
                sock.sendto(encode_tune(vfo_hz), (peer_host, self._spec.radio_port))
            except OSError as exc:
                logger.warning("UDP IQ tune command failed: %s", exc)

    def _deliver(self, block: IqBlock) -> None:
        with self._lock:
            callback = self._callback
        if callback is None:
            return
        try:
            callback(block)
        except Exception:  # noqa: BLE001 - reader thread must survive consumers
            if not self._callback_warned:
                self._callback_warned = True
                logger.exception("IqBlock on_block callback raised; continuing")
        else:
            self._callback_warned = False

"""SoapySDR-backed :class:`IqSource` (MOR-3155).

The only module that imports ``SoapySDR``, lazily through
:mod:`rigplane.core._optional_deps`.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import math
import os
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import asdict, replace
from importlib import import_module
from pathlib import Path
from typing import Any, Callable

from rigplane.core._optional_deps import _require_numpy, _require_soapysdr

from .descriptors import (
    SOAPY_DISCOVERY_RULES,
    IqDevicePath,
    IqDiscoveryReason,
    IqParameterValue,
    IqProviderDiscovery,
    choose_device_paths,
)
from .types import (
    IqBlock,
    IqFailureReason,
    IqSourceError,
    IqSourceFacts,
    SdrConfig,
    SoapySourceSpec,
)

__all__ = ["SoapyIqSource"]

logger = logging.getLogger(__name__)

_SLEEP_CHUNK_S = 0.25
_CLOSE_JOIN_TIMEOUT_S = 5.0
_STREAM_TIMEOUT_S = 2.0
# frequency_range_hz() result before the first successful connect:
# permissive, so pre-connect callers never see an out-of-range answer.
_PERMISSIVE_RANGE_HZ = (0, 6_000_000_000)
_DISCOVERY_COMMAND = "--internal-soapy-discovery"


def _soapy_kwargs_to_string(soapy: Any, values: Mapping[str, str]) -> str:
    # The binding's own type: an empty result of KwargsFromString (the SWIG module
    # exposes no public Kwargs class name we can rely on across versions).
    kwargs = soapy.KwargsFromString("")
    for key, value in values.items():
        kwargs[key] = value
    return str(soapy.KwargsToString(kwargs))


def _sdrplay_api_unavailable(message: str) -> bool:
    text = message.casefold()
    return "sdrplay_api_servicenotresponding" in text or (
        "sdrplay_api_open" in text and ("failed" in text or "error" in text)
    )


def _soapy_device_paths(
    soapy: Any,
    filters: Mapping[str, str],
    matches: list[Any],
    drivers: set[str],
    rate: int | None = None,
) -> tuple[IqDevicePath, ...]:
    driver = filters.get("driver")
    rows: list[tuple[str, IqDevicePath]] = []
    for match in matches:
        observed = dict(match)
        params = {**filters, **observed}
        if params.get("driver") not in drivers:
            continue
        label = params.get("label") or params.get("driver") or "SoapySDR"
        if "," in label and len(params) > 2:
            params.pop("label", None)
        args = _soapy_kwargs_to_string(soapy, params)
        if dict(soapy.KwargsFromString(args)) == params:
            serial = observed.get("serial")
            is_remote = "remote" in (driver, params["driver"])
            hardware_name = params.get("hardware")
            physical_id = None
            preference = 0
            for rule in SOAPY_DISCOVERY_RULES:
                if (
                    all(observed.get(key) == value for key, value in rule.match.items())
                    and all(observed.get(key) for key in rule.required)
                    and any(
                        rule.hardware_name.casefold() in name.casefold()
                        for name in (label, hardware_name or "")
                    )
                ):
                    physical_id = f"soapy:{rule.identity}:{serial}"
                    preference = rule.preference + rule.preference_values.get(
                        observed.get(rule.preference_key, ""), 0
                    )
                    label = f"{rule.label} ({serial})"
                    hardware_name = rule.hardware_name
                    break
            if physical_id is None and is_remote:
                serial = None
            config: dict[str, IqParameterValue] = {"device_args": args}
            if rate is not None:
                config["sample_rate_hz"] = rate
            rows.append(
                (
                    args,
                    IqDevicePath(
                        "soapy",
                        label,
                        config,
                        sample_rate_hz=rate,
                        physical_id=physical_id,
                        hardware_name=hardware_name,
                        serial=serial,
                        preference=preference,
                    ),
                )
            )

    counts = Counter(args for args, _ in rows)
    unique = tuple(path for args, path in rows if counts[args] == 1)
    return unique


def _inspect_soapy(device_args: str, rate: int | None = None) -> IqProviderDiscovery:
    try:
        soapy = import_module("SoapySDR")
    except ModuleNotFoundError as exc:
        return IqProviderDiscovery(
            "binding_missing" if exc.name == "SoapySDR" else "native_loader_failed",
            "not_probed",
        )
    except Exception:  # noqa: BLE001 - the binding raises a plain Exception on ABI mismatch
        return IqProviderDiscovery("native_loader_failed", "not_probed")

    filters = dict(soapy.KwargsFromString(device_args))
    driver = filters.get("driver")
    drivers: set[str] = set()
    failed = False
    reason: IqDiscoveryReason | None = None
    for path in soapy.listModules():
        load_error = soapy.loadModule(path)
        entries = dict(soapy.getLoaderResult(path))
        drivers.update(name for name, error in entries.items() if not error)
        failed |= any(
            error for name, error in entries.items() if driver in (None, name)
        )
        sdrplay_module = "sdrplaysupport" in Path(path).name.casefold()
        if load_error and (
            driver is None
            or f"{driver.casefold()}support" in Path(path).name.casefold()
        ):
            failed = True
            if sdrplay_module and any(
                "sdrplay_api" in line
                and any(
                    token in line
                    for token in ("not loaded", "not found", "no such file")
                )
                for line in load_error.casefold().splitlines()
            ):
                reason = "vendor_api_missing"
    drivers.discard("null")
    if (driver is not None and driver not in drivers) or not drivers:
        return IqProviderDiscovery(
            "native_loader_failed" if failed else "module_missing",
            "not_probed",
            reason=reason,
        )

    try:
        matches = soapy.Device.enumerate(filters)
    except OSError as exc:
        if driver == "remote" and exc.errno == errno.ECONNREFUSED:
            reason = "remote_connection_refused"
        return IqProviderDiscovery(
            "available", "busy" if exc.errno == errno.EBUSY else "error", reason=reason
        )
    except RuntimeError as exc:
        if driver == "remote" and "connection refused" in str(exc).casefold():
            reason = "remote_connection_refused"
        elif _sdrplay_api_unavailable(str(exc)):
            reason = "vendor_api_unavailable"
        return IqProviderDiscovery("available", "error", reason=reason)

    unique = _soapy_device_paths(soapy, filters, matches, drivers, rate)
    if unique:
        return IqProviderDiscovery("available", "found", unique, reason=reason)
    return IqProviderDiscovery(
        "available", "error" if matches or reason else "empty", reason=reason
    )


def _discovery_main() -> None:
    from .runtime import apply_remote_only_env, uses_remote_driver

    args, rate, root = json.load(sys.stdin)
    os.environ["SOAPY_SDR_LOG_LEVEL"] = "DEBUG"
    apply_remote_only_env(args, create_root=lambda: root)
    result = _inspect_soapy(args, rate)
    if result.availability == "available" and result.state != "busy":
        native_log = Path(root, "native.log").read_text(
            encoding="utf-8", errors="replace"
        )
        if (
            not result.paths
            and uses_remote_driver(args)
            and "connection refused" in native_log.casefold()
        ):
            result = replace(result, state="error", reason="remote_connection_refused")
        elif any(_sdrplay_api_unavailable(line) for line in native_log.splitlines()):
            result = replace(
                result,
                state="found" if result.paths else "error",
                reason="vendor_api_unavailable",
            )
    Path(root, "result.json").write_text(json.dumps(asdict(result)), encoding="utf-8")


async def discover_soapy(params: Mapping[str, object]) -> IqProviderDiscovery:
    args = params.get("device_args", "")
    rate = params.get("sample_rate_hz")
    if not isinstance(args, str):
        raise ValueError("device_args: expected string")
    if rate is not None and (type(rate) is not int or rate <= 0):
        raise ValueError("sample_rate_hz: expected positive integer")
    # Keep probing independent of the live process's Soapy plugin loader.
    command = (
        (sys.executable, _DISCOVERY_COMMAND)
        if getattr(sys, "frozen", False)
        else (
            sys.executable,
            "-c",
            "from rigplane.sdr.soapy_source import _discovery_main; _discovery_main()",
        )
    )
    with tempfile.TemporaryDirectory(prefix="rigplane-iq-probe-") as root:
        with Path(root, "native.log").open("wb") as log:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=log,
                stderr=log,
            )
        try:
            await process.communicate(json.dumps((args, rate, root)).encode())
        except asyncio.CancelledError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise
        if process.returncode:
            return IqProviderDiscovery("unknown", "error")
        result = json.loads(Path(root, "result.json").read_text("utf-8"))
    return IqProviderDiscovery(
        result["availability"],
        result["state"],
        tuple(
            IqDevicePath(
                **{**path, "capabilities": IqSourceFacts(**path["capabilities"])}
            )
            for path in result["paths"]
        ),
        reason=result["reason"],
    )


class _SoapySession:
    """One live device + RX stream, used only on the reader thread."""

    def __init__(
        self,
        device: Any,
        *,
        rx: int,
        ppm: float,
        hw_ppm: bool,
    ) -> None:
        self._device = device
        self._rx = rx
        self._ppm = ppm
        self._hw_ppm = hw_ppm
        self._stream: Any = None
        self._applied_generation: int | None = None

    def apply_config(
        self,
        generation: int,
        center_freq_hz: int | None,
        sample_rate_hz: int,
        gain_db: float | None,
    ) -> bool:
        """Push rate/gain/frequency once per ``generation``.

        ``center_freq_hz is None`` (no centre requested yet) skips
        ``setFrequency`` — 0 Hz is out of RTL-SDR range — while rate
        and gain still apply.
        """
        if generation == self._applied_generation:
            return False
        self._device.setSampleRate(self._rx, 0, sample_rate_hz)
        if gain_db is None:
            self._device.setGainMode(self._rx, 0, True)
        else:
            self._device.setGainMode(self._rx, 0, False)
            self._device.setGain(self._rx, 0, gain_db)
        if center_freq_hz is not None:
            if not self._hw_ppm and self._ppm != 0.0:
                center_freq_hz = int(center_freq_hz / (1.0 + self._ppm * 1e-6))
            self._device.setFrequency(self._rx, 0, center_freq_hz)
        self._applied_generation = generation
        return True

    def read_sample_rate(self) -> int:
        rate = self._device.getSampleRate(self._rx, 0)
        if not math.isfinite(rate) or round(rate) <= 0:
            raise ValueError("SoapySDR returned an invalid RX sample rate")
        return round(rate)

    def open_stream(self, cf32: int) -> None:
        """Set up and activate the CF32 RX stream."""
        self._stream = self._device.setupStream(self._rx, cf32, [0], {})
        self._device.activateStream(self._stream)

    def read(self, buffer: Any, num_elems: int, timeout_us: int) -> Any:
        """One ``readStream`` call; returns the stream-result object."""
        return self._device.readStream(
            self._stream, [buffer], num_elems, timeoutUs=timeout_us
        )

    def close(self) -> None:
        """Deactivate and close the stream; best-effort, idempotent."""
        stream = self._stream
        self._stream = None
        if stream is None:
            return
        try:
            self._device.deactivateStream(stream)
        except Exception:  # noqa: BLE001 - teardown must still closeStream
            logger.debug("deactivateStream failed", exc_info=True)
        try:
            self._device.closeStream(stream)
        except Exception:  # noqa: BLE001 - best-effort teardown
            logger.debug("closeStream failed", exc_info=True)


class SoapyIqSource:
    """SoapySDR device as an :class:`~rigplane.sdr.protocol.IqSource`.

    All device I/O — the initial open included — happens on a daemon
    reader thread; ``open()`` never blocks the caller's event loop. On
    device loss the session is torn down, one warning is logged per
    incident, and reopening is retried with exponential backoff.
    ``is_open`` tracks the requested lifecycle (``open()`` …
    ``close()``) and stays ``True`` across transparent reconnects.

    Args:
        config: Device/stream parameters. ``device_args``,
            ``extra_settings``, ``sample_rate_hz``, ``gain_db``, and
            ``ppm`` are applied on every (re)connect.
        block_size: Reusable read-buffer size in samples; each delivered
            block carries the number of samples the device returned.
        read_timeout_us: Per-read ``readStream`` timeout.
        min_retry_s: Initial reconnect delay; doubled per failed attempt.
        max_retry_s: Reconnect-delay cap.
        clock: Timestamp source for emitted blocks.
        sleep: Sleep primitive used for backoff waits.

    Raises:
        ImportError: The SoapySDR bindings are not installed.
        ValueError: ``block_size`` or ``min_retry_s`` is not positive,
            or ``max_retry_s`` is below ``min_retry_s``.
    """

    def __init__(
        self,
        config: SdrConfig,
        *,
        block_size: int = 65_536,
        read_timeout_us: int = 100_000,
        min_retry_s: float = 1.0,
        max_retry_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        _require_soapysdr()
        import SoapySDR  # type: ignore[import-not-found]

        _require_numpy()
        import numpy as np

        if block_size <= 0:
            raise ValueError(f"block_size must be positive, got {block_size}")
        if min_retry_s <= 0:
            raise ValueError(f"min_retry_s must be positive, got {min_retry_s}")
        if max_retry_s < min_retry_s:
            raise ValueError(
                f"max_retry_s ({max_retry_s}) must be >= min_retry_s ({min_retry_s})"
            )

        self._config = config
        self._sdr = SoapySDR
        self._block_size = int(block_size)
        self._read_timeout_us = int(read_timeout_us)
        self._min_retry_s = float(min_retry_s)
        self._max_retry_s = float(max_retry_s)
        self._clock = clock
        self._sleep = sleep

        self._buffer: Any = np.empty(self._block_size, dtype=np.complex64)

        self._lock = threading.Lock()
        self._center_freq = 0
        self._center_requested = False
        self._requested_sample_rate = int(config.sample_rate_hz)
        self._effective_sample_rate: int | None = None
        self._reported_rate_mismatch: tuple[int, int] | None = None
        self._gain_db = config.gain_db
        self._config_generation = 1
        self._frequency_range: tuple[int, int] | None = None
        self._callback: Callable[[IqBlock], None] | None = None

        self._is_open = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._callback_warned = False
        self._failure_reason: IqFailureReason | None = None
        self._failure_detail: str | None = None
        self._pinned_args: dict[str, str] | None = None
        self._resolved_spec: SoapySourceSpec | None = None

    @property
    def resolved_spec(self) -> SoapySourceSpec | None:
        return self._resolved_spec

    @property
    def failure_reason(self) -> IqFailureReason | None:
        return self._failure_reason

    @property
    def failure_detail(self) -> str | None:
        return self._failure_detail

    # -- IqSource lifecycle ---------------------------------------------------

    def open(self) -> None:
        """Start the reader thread; idempotent — the device connects there."""
        if self._is_open:
            return
        self._is_open = True
        with self._lock:
            self._effective_sample_rate = None
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._reader_loop,
            name="SoapyIqSource-reader",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        """Stop the reader thread and tear down any live stream; idempotent."""
        self._is_open = False
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_CLOSE_JOIN_TIMEOUT_S)
            if thread.is_alive():
                logger.error(
                    "SoapyIqSource reader thread did not stop within %.1f s",
                    _CLOSE_JOIN_TIMEOUT_S,
                )
        self._thread = None

    @property
    def is_open(self) -> bool:
        """Whether the source is in the open lifecycle state."""
        return self._is_open

    @property
    def facts(self) -> IqSourceFacts:
        """SoapySDR sources tune independently of the radio VFO."""
        return IqSourceFacts()

    # -- IqSource configuration ----------------------------------------------

    def set_center_freq(self, hz: int) -> None:
        """Request a new center frequency; applied on the reader thread."""
        with self._lock:
            self._center_freq = int(hz)
            self._center_requested = True
            self._config_generation += 1

    @property
    def center_freq_hz(self) -> int:
        """Requested (PPM-corrected) center frequency in Hz."""
        with self._lock:
            return self._center_freq

    def set_sample_rate(self, hz: int) -> None:
        """Request a new sample rate; applied on the reader thread."""
        with self._lock:
            self._requested_sample_rate = int(hz)
            self._config_generation += 1

    @property
    def sample_rate_hz(self) -> int:
        """Current sample rate in Hz."""
        with self._lock:
            return self._effective_sample_rate or self._requested_sample_rate

    def set_gain(self, db: float | None) -> None:
        """Request a gain change; ``None`` enables device AGC."""
        with self._lock:
            self._gain_db = None if db is None else float(db)
            self._config_generation += 1

    def frequency_range_hz(self) -> tuple[int, int]:
        """Tunable ``(low, high)`` range in Hz.

        Returns the permissive default ``(0, 6_000_000_000)`` until the
        first successful connect; never raises, so callers may use it
        before the reader thread has connected. Afterwards, the range
        reported by the device (cached from its last connect).
        """
        with self._lock:
            if self._frequency_range is None:
                return _PERMISSIVE_RANGE_HZ
            return self._frequency_range

    # -- IqSource streaming ---------------------------------------------------

    def on_block(self, callback: Callable[[IqBlock], None] | None) -> None:
        """Set (or clear with ``None``) the single block callback."""
        with self._lock:
            self._callback = callback

    # -- internals ------------------------------------------------------------

    def _reader_loop(self) -> None:
        """Connect, stream, and reconnect with backoff until stopped."""
        backoff_s = self._min_retry_s
        warned = False
        while not self._stop.is_set():
            session = None
            saw_live_read = False
            try:
                session = self._open_session()
                saw_live_read = self._stream_loop(session)
            except Exception as exc:  # noqa: BLE001 - any device error reconnects
                if not self._stop.is_set():
                    previous = (self._failure_reason, self._failure_detail)
                    reason = (
                        exc.reason
                        if isinstance(exc, IqSourceError)
                        else "device_busy"
                        if isinstance(exc, OSError) and exc.errno == errno.EBUSY
                        else "unknown"
                    )
                    detail = "".join(
                        c if c.isprintable() else " "
                        for c in f"{type(exc).__name__}: {exc}"
                    )[:300]
                    self._failure_detail = detail
                    self._failure_reason = reason
                    driver = next(
                        (
                            part.partition("=")[2].strip()
                            for part in self._config.device_args.split(",")
                            if part.partition("=")[0].strip() == "driver"
                        ),
                        "unknown",
                    )
                    if previous == (reason, detail):
                        logger.debug(
                            "SoapySDR driver=%s still failing (%s): %s; retrying",
                            driver,
                            reason,
                            detail,
                        )
                    else:
                        warned = True
                        logger.warning(
                            "SoapySDR driver=%s device error (%s): %s; reconnecting with backoff",
                            driver,
                            reason,
                            detail,
                            exc_info=previous[0] is None,
                        )
            finally:
                if session is not None:
                    session.close()
            if saw_live_read:
                if warned:
                    logger.info("SoapySDR stream recovered")
                    warned = False
                backoff_s = self._min_retry_s
            if self._stop.is_set():
                break
            self._sleep_interruptible(backoff_s)
            backoff_s = min(backoff_s * 2.0, self._max_retry_s)

    def _open_session(self) -> _SoapySession:
        """Open and fully configure the device; runs on the reader thread."""
        sdr = self._sdr
        args = self._pinned_args or dict(sdr.KwargsFromString(self._config.device_args))
        matches = sdr.Device.enumerate(args)
        if not matches:
            raise IqSourceError("no_device")
        paths = _soapy_device_paths(
            sdr,
            args,
            matches,
            {str(dict(row).get("driver", args.get("driver", ""))) for row in matches},
        )
        choices = choose_device_paths(paths, ())
        if not choices:
            raise IqSourceError("no_device")
        selected_args = choices[0].path["device_args"]
        assert isinstance(selected_args, str)
        selected = dict(sdr.KwargsFromString(selected_args))
        try:
            device = sdr.Device(selected)
        except RuntimeError as exc:
            message = str(exc).casefold()
            if "device or resource busy" in message or "device is busy" in message:
                raise IqSourceError("device_busy") from exc
            # A remote server can collapse several causes into one empty result.
            if dict(args).get("driver") != "remote" and any(
                item in message for item in ("no match", "no device found")
            ):
                raise IqSourceError("no_device") from exc
            raise
        for key, value in self._config.extra_settings.items():
            device.writeSetting(key, value)

        hw_ppm = True
        if self._config.ppm != 0.0:
            try:
                device.setFrequencyCorrection(sdr.SOAPY_SDR_RX, 0, self._config.ppm)
            except Exception:  # noqa: BLE001 - capability probe
                hw_ppm = False
        session = _SoapySession(
            device,
            rx=sdr.SOAPY_SDR_RX,
            ppm=self._config.ppm,
            hw_ppm=hw_ppm,
        )
        try:
            generation, center, rate, gain = self._config_snapshot()
            session.apply_config(generation, center, rate, gain)
            session.open_stream(sdr.SOAPY_SDR_CF32)
            self._record_sample_rate(session, rate)

            ranges = device.getFrequencyRange(sdr.SOAPY_SDR_RX, 0)
            with self._lock:
                self._frequency_range = (
                    int(min(r.minimum() for r in ranges)),
                    int(max(r.maximum() for r in ranges)),
                )
        except BaseException:
            session.close()
            raise
        self._pinned_args = selected
        if selected.get("serial"):
            self._resolved_spec = SoapySourceSpec(
                replace(
                    self._config, device_args=_soapy_kwargs_to_string(sdr, selected)
                )
            )
        return session

    def _config_snapshot(self) -> tuple[int, int | None, int, float | None]:
        """Generation, centre (``None`` until first request), rate, gain."""
        with self._lock:
            center = self._center_freq if self._center_requested else None
            return (
                self._config_generation,
                center,
                self._requested_sample_rate,
                self._gain_db,
            )

    def _record_sample_rate(self, session: _SoapySession, requested: int) -> None:
        effective = session.read_sample_rate()
        with self._lock:
            self._effective_sample_rate = effective
        mismatch = (requested, effective) if effective != requested else None
        if mismatch is not None and mismatch != self._reported_rate_mismatch:
            logger.warning(
                "SoapySDR requested %d Hz and is streaming at %d Hz", *mismatch
            )
        self._reported_rate_mismatch = mismatch

    def _stream_loop(self, session: _SoapySession) -> bool:
        """Read blocks until stopped or a device error; returns liveness."""
        sdr = self._sdr
        saw_live_read = False
        last_samples_at = self._clock()
        pending_overflow = False
        while not self._stop.is_set():
            generation, center, rate, gain = self._config_snapshot()
            if session.apply_config(generation, center, rate, gain):
                self._record_sample_rate(session, rate)

            result = session.read(self._buffer, self._block_size, self._read_timeout_us)
            ret = result.ret
            if ret in (sdr.SOAPY_SDR_TIMEOUT, 0, sdr.SOAPY_SDR_OVERFLOW):
                if self._clock() - last_samples_at >= _STREAM_TIMEOUT_S:
                    raise IqSourceError("stream_stalled")
                pending_overflow |= ret == sdr.SOAPY_SDR_OVERFLOW
                continue
            if ret < 0:
                raise RuntimeError(f"readStream returned {ret}")
            saw_live_read = True
            last_samples_at = self._clock()

            block = IqBlock(
                samples=self._buffer[:ret].copy(),
                center_freq_hz=center or 0,
                sample_rate_hz=self.sample_rate_hz,
                timestamp_s=last_samples_at,
                overflow=pending_overflow,
            )
            pending_overflow = False
            self._failure_reason = None
            self._failure_detail = None
            self._deliver(block)
        return saw_live_read

    def _deliver(self, block: IqBlock) -> None:
        """Invoke the block callback, surviving a raising consumer."""
        with self._lock:
            callback = self._callback
        if callback is None:
            return
        try:
            callback(block)
        except Exception:  # noqa: BLE001 - the reader thread must survive
            if not self._callback_warned:
                self._callback_warned = True
                logger.exception("IqBlock on_block callback raised; continuing")
        else:
            self._callback_warned = False

    def _sleep_interruptible(self, seconds: float) -> None:
        """Sleep in chunks so ``close()`` wakes the reader quickly."""
        remaining = seconds
        while remaining > 0.0 and not self._stop.is_set():
            chunk = min(remaining, _SLEEP_CHUNK_S)
            self._sleep(chunk)
            remaining -= chunk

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
from rigplane.scope.stats import SourceStatsRecorder

from .descriptors import (
    SOAPY_AGC,
    SOAPY_AGC_SETPOINT,
    SOAPY_ANTENNA,
    SOAPY_DEVICE_RULES,
    SOAPY_GAIN,
    IqDevicePath,
    IqDiscoveryReason,
    IqParameterValue,
    IqProviderDiscovery,
    SoapyDeviceRule,
)
from .protocol import IqSourceStats, IqStartupTiming
from .types import (
    IqBlock,
    IqFailureReason,
    IqLevelMeter,
    IqSourceError,
    IqSourceFacts,
    IqSourceStatsSnapshot,
    SdrConfig,
)

__all__ = ["SoapyIqSource"]

logger = logging.getLogger(__name__)

_SLEEP_CHUNK_S = 0.25
_CLOSE_JOIN_TIMEOUT_S = 5.0
# frequency_range_hz() result before the first successful connect:
# permissive, so pre-connect callers never see an out-of-range answer.
_PERMISSIVE_RANGE_HZ = (0, 6_000_000_000)


def _sdrplay_api_unavailable(message: str) -> bool:
    text = message.casefold()
    return "sdrplay_api_servicenotresponding" in text or (
        "sdrplay_api_open" in text and ("failed" in text or "error" in text)
    )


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
        if load_error and (driver is None or (driver == "sdrplay" and sdrplay_module)):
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
        return IqProviderDiscovery(
            "available", "busy" if exc.errno == errno.EBUSY else "error", reason=reason
        )
    except RuntimeError as exc:
        if _sdrplay_api_unavailable(str(exc)):
            reason = "vendor_api_unavailable"
        return IqProviderDiscovery("available", "error", reason=reason)

    rows: list[tuple[str, IqDevicePath]] = []
    for match in matches:
        observed = dict(match)
        params = {**filters, **observed}
        if params.get("driver") not in drivers:
            continue
        label = params.get("label") or params.get("driver") or "SoapySDR"
        if "," in label and len(params) > 2:
            params.pop("label", None)
        args = soapy.KwargsToString(params)
        if dict(soapy.KwargsFromString(args)) == params:
            serial = observed.get("serial")
            is_remote = "remote" in (driver, params["driver"])
            remote_endpoint = (
                params.get("remote")
                if params["driver"] == "remote"
                and observed.get("remote:driver") == "sdrplay"
                else None
            )
            hardware_name = params.get("hardware")
            physical_id = None
            preference = 0
            if (
                serial
                and (
                    remote_endpoint or (not is_remote and params["driver"] == "sdrplay")
                )
                and any(
                    "rspduo" in name.casefold() for name in (label, hardware_name or "")
                )
            ):
                physical_id = f"soapy:sdrplay:rspduo:{serial}"
                preference = int(params.get("mode") == "ST")
                label = f"SDRplay RSPduo ({serial})"
                hardware_name = "RSPduo"
                if remote_endpoint:
                    remote_identity = json.dumps((remote_endpoint, serial))
                    physical_id = f"soapy:remote:sdrplay:rspduo:{remote_identity}"
                    label = f"{label} at {remote_endpoint}"
            elif is_remote:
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
    if unique:
        return IqProviderDiscovery("available", "found", unique, reason=reason)
    return IqProviderDiscovery(
        "available", "error" if matches or reason else "empty", reason=reason
    )


def _discovery_main() -> None:
    from .runtime import apply_remote_only_env

    args, rate, root = json.load(sys.stdin)
    apply_remote_only_env(args, create_root=lambda: root)
    result = _inspect_soapy(args, rate)
    if result.availability == "available" and result.state != "busy":
        with Path(root, "native.log").open(encoding="utf-8", errors="replace") as log:
            if any(_sdrplay_api_unavailable(line) for line in log):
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
    child_args: tuple[str, ...]
    if getattr(sys, "frozen", False):
        child_args = ("--internal-soapy-discovery",)
    else:
        child_args = (
            "-c",
            "from rigplane.sdr.soapy_source import _discovery_main; _discovery_main()",
        )
    # Keep probing independent of the live process's Soapy plugin loader.
    with tempfile.TemporaryDirectory(prefix="rigplane-iq-probe-") as root:
        with Path(root, "native.log").open("wb") as log:
            try:
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    *child_args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=log,
                    stderr=log,
                )
            except OSError:
                return IqProviderDiscovery("unknown", "error")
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

    def decode_path(path: dict[str, Any]) -> IqDevicePath:
        facts = path["capabilities"]
        facts["antennas"] = tuple(facts.get("antennas", ()))
        return IqDevicePath(**{**path, "capabilities": IqSourceFacts(**facts)})

    return IqProviderDiscovery(
        result["availability"],
        result["state"],
        tuple(decode_path(path) for path in result["paths"]),
        reason=result["reason"],
    )


class _SoapySession:
    """One live device + RX stream, used only on the reader thread."""

    def __init__(
        self,
        device: Any,
        *,
        rx: int,
        config: SdrConfig,
        rule: SoapyDeviceRule | None,
    ) -> None:
        self._device = device
        self._rx = rx
        self._config = config
        self._rule = rule
        self._hw_ppm = True
        self._stream: Any = None
        self._applied_generation: int | None = None
        self._rate: int | None = None
        self._gain: tuple[bool, float | None] | None = None
        self._has_dc_mode = False
        self.facts = IqSourceFacts()
        self.gains: dict[str, float] = {}

    def _read_optional(self, method: str, *args: object) -> Any:
        try:
            return getattr(self._device, method)(self._rx, 0, *args)
        except Exception:  # noqa: BLE001 - optional readback must not interrupt RX
            logger.debug("SoapySDR %s readback unavailable", method, exc_info=True)
            return None

    def _setpoint(self, rate: int) -> tuple[str, str] | None:
        value = self._config.agc_setpoint_dbfs
        if value is None:
            return None
        rule = self._rule
        try:
            SOAPY_AGC_SETPOINT.validate(value)
            if rule is None or rule.agc_setpoint is None:
                raise ValueError(
                    "agc_setpoint_dbfs: this IQ driver has no setpoint setting"
                )
            # The provider's setting takes whole dBFS, even if the config used -30.0.
            parameter = rule.agc_setpoint
            for minimum_rate, minimum_dbfs in rule.agc_min_by_rate:
                if rate >= minimum_rate:
                    parameter = replace(parameter, minimum=minimum_dbfs)
            encoded = int(value) if parameter.value_type == "integer" else value
            if encoded != value:
                raise ValueError(
                    "agc_setpoint_dbfs: this IQ driver requires whole dBFS"
                )
            parameter.validate(encoded)
        except ValueError as exc:
            raise IqSourceError("invalid_setting", str(exc)) from exc
        return parameter.name, str(encoded)

    def configure_device(self, rate: int) -> None:
        config = self._config
        antennas = (
            self._device.listAntennas(self._rx, 0)
            if config.antenna is not None
            else self._read_optional("listAntennas")
        )
        antennas = tuple(antennas or ())
        self.facts = IqSourceFacts(antennas=antennas)
        try:
            SOAPY_ANTENNA.validate(config.antenna, choices=self.facts.antennas)
        except ValueError as exc:
            raise IqSourceError("invalid_setting") from exc
        try:
            SOAPY_AGC.validate(config.agc)
            SOAPY_GAIN.validate(config.gain_db)
        except ValueError as exc:
            raise IqSourceError("invalid_setting", str(exc)) from exc

        settings = dict(config.extra_settings)
        overridden = [
            parameter.name
            for parameter in (SOAPY_ANTENNA, SOAPY_AGC, SOAPY_GAIN)
            if getattr(config, parameter.name) is not None
        ]
        setpoint = self._setpoint(rate)
        if setpoint is not None:
            overridden.extend((SOAPY_AGC_SETPOINT.name, setpoint[0]))
        for key in overridden:
            if key in settings:
                logger.warning(
                    "Typed IQ configuration overrides extra_settings[%r]", key
                )
                del settings[key]
        if setpoint is not None:
            settings[setpoint[0]] = setpoint[1]
        for key, value in settings.items():
            self._device.writeSetting(key, value)
        if config.antenna is not None:
            self._device.setAntenna(self._rx, 0, config.antenna)
        if config.ppm != 0.0:
            try:
                self._device.setFrequencyCorrection(self._rx, 0, config.ppm)
            except Exception:  # noqa: BLE001 - capability probe
                self._hw_ppm = False

    def enable_dc_correction(self) -> None:
        self._has_dc_mode = bool(self._read_optional("hasDCOffsetMode"))
        if self._has_dc_mode:
            self._device.setDCOffsetMode(self._rx, 0, True)

    def refresh_facts(self, rate: int) -> None:
        bandwidth = self._read_optional("getBandwidth") or 0
        dc_mode = self._read_optional("getDCOffsetMode") if self._has_dc_mode else None
        rule = self._rule
        self.facts = replace(
            self.facts,
            usable_bandwidth_hz=round(bandwidth)
            if math.isfinite(bandwidth) and bandwidth >= 1
            else None,
            dc_correction=dc_mode,
            dc_blank_hz=rule.dc_blank_hz_by_rate.get(rate)
            if rule is not None and dc_mode is rule.dc_correction
            else None,
        )

    def refresh_gains(self) -> None:
        gains = {}
        for name in self._read_optional("listGains") or ():
            value = self._read_optional("getGain", name)
            if value is not None and math.isfinite(value):
                gains[name] = float(value)
        self.gains = gains

    def apply_config(
        self,
        generation: int,
        center_freq_hz: int | None,
        sample_rate_hz: int,
        agc: bool,
        gain_db: float | None,
    ) -> bool:
        """Push rate/gain/frequency once per ``generation``.

        ``center_freq_hz is None`` (no centre requested yet) skips
        ``setFrequency`` — 0 Hz is out of RTL-SDR range — while rate
        and gain still apply.
        """
        if generation == self._applied_generation:
            return False
        rate_changed = sample_rate_hz != self._rate
        gain_changed = (agc, gain_db) != self._gain
        if rate_changed:
            if self._rate is not None:
                self._setpoint(sample_rate_hz)
            self._device.setSampleRate(self._rx, 0, sample_rate_hz)
        if rate_changed or gain_changed:
            self._device.setGainMode(self._rx, 0, agc)
            if not agc and gain_db is not None:
                self._device.setGain(self._rx, 0, gain_db)
        if center_freq_hz is not None:
            if not self._hw_ppm:
                center_freq_hz = int(center_freq_hz / (1.0 + self._config.ppm * 1e-6))
            self._device.setFrequency(self._rx, 0, center_freq_hz)
        self._applied_generation = generation
        self._rate = sample_rate_hz
        self._gain = (agc, gain_db)
        return rate_changed or gain_changed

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


class SoapyIqSource(IqStartupTiming, IqSourceStats):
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
        self._sample_rate: int = int(config.sample_rate_hz)
        self._gain_db = config.gain_db
        self._agc = config.gain_db is None if config.agc is None else config.agc
        self._config_generation = 1
        self._frequency_range: tuple[int, int] | None = None
        self._callback: Callable[[IqBlock], None] | None = None

        self._is_open = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._callback_warned = False
        self._source_epoch = 0
        self._stream_activated_at: float | None = None
        self._first_sample_delay_s: float | None = None
        self._startup_high_water_s = 0.0
        self._reader_stats = SourceStatsRecorder()
        self._facts = IqSourceFacts()
        self._gains: dict[str, float] = {}
        self._levels = IqLevelMeter()
        self._failure_reason: IqFailureReason | None = None
        self._failure_detail: str | None = None

    @property
    def failure_reason(self) -> IqFailureReason | None:
        with self._lock:
            return self._failure_reason

    @property
    def failure_detail(self) -> str | None:
        with self._lock:
            return self._failure_detail

    @property
    def stream_activated_at(self) -> float | None:
        with self._lock:
            return self._stream_activated_at

    @property
    def startup_high_water_s(self) -> float:
        with self._lock:
            return self._startup_high_water_s

    def source_stats(self) -> IqSourceStatsSnapshot:
        with self._lock:
            return IqSourceStatsSnapshot(
                **asdict(self._reader_stats.snapshot()),
                usable_bandwidth_hz=self._facts.usable_bandwidth_hz,
                levels=self._levels.snapshot(self._clock(), self._gains),
            )

    # -- IqSource lifecycle ---------------------------------------------------

    def open(self) -> None:
        """Start the reader thread; idempotent — the device connects there."""
        if self._is_open:
            return
        self._is_open = True
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._reader_loop,
            name="SoapyIqSource-reader",
            daemon=True,
        )
        try:
            self._thread.start()
        except RuntimeError:
            self._thread = None
            self._is_open = False
            raise

    def close(self) -> None:
        """Stop the reader thread and tear down any live stream; idempotent."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_CLOSE_JOIN_TIMEOUT_S)
            if thread.is_alive():
                raise TimeoutError(
                    f"SoapyIqSource reader did not stop within {_CLOSE_JOIN_TIMEOUT_S:.1f} s"
                )
        self._thread = None
        self._is_open = False

    @property
    def is_open(self) -> bool:
        """Whether the source is in the open lifecycle state."""
        return self._is_open

    @property
    def facts(self) -> IqSourceFacts:
        """Read the latest facts published by the reader after configuration."""
        with self._lock:
            return self._facts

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
            self._sample_rate = int(hz)
            self._config_generation += 1

    @property
    def sample_rate_hz(self) -> int:
        """Current sample rate in Hz."""
        with self._lock:
            return self._sample_rate

    def set_gain(self, db: float | None) -> None:
        """Request a gain change; ``None`` enables device AGC."""
        with self._lock:
            self._gain_db = None if db is None else float(db)
            self._agc = db is None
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
                    with self._lock:
                        self._failure_reason = (
                            exc.reason
                            if isinstance(exc, IqSourceError)
                            else "device_busy"
                            if isinstance(exc, OSError) and exc.errno == errno.EBUSY
                            else "no_device"
                            if isinstance(exc, OSError)
                            and exc.errno in (errno.ENODEV, errno.ENXIO)
                            else "remote_connection_refused"
                            if isinstance(exc, ConnectionRefusedError)
                            else "vendor_api_unavailable"
                            if _sdrplay_api_unavailable(str(exc))
                            else "stream_stalled"
                            if session is not None
                            else "unknown"
                        )
                        self._failure_detail = str(exc)
                    if warned:
                        logger.debug("SoapySDR still failing (%s); retrying", exc)
                    else:
                        warned = True
                        logger.warning(
                            "SoapySDR device error (%s); reconnecting with backoff",
                            exc.__cause__ or exc,
                        )
            finally:
                if session is not None:
                    session.close()
                with self._lock:
                    self._stream_activated_at = None
                    self._facts = IqSourceFacts()
                    self._gains = {}
                    self._levels = IqLevelMeter()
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
        args = dict(sdr.KwargsFromString(self._config.device_args))
        device = sdr.Device(args)
        # SoapyRemote forwards getDriverKey() to the server's open device.
        driver = ""
        with suppress(AttributeError, NotImplementedError):
            driver = device.getDriverKey()
        identity = {"driver": driver.casefold()} if driver else args
        rule = next(
            (
                rule
                for rule in SOAPY_DEVICE_RULES
                if any(match.items() <= identity.items() for match in rule.matches)
            ),
            None,
        )
        session = _SoapySession(
            device,
            rx=sdr.SOAPY_SDR_RX,
            config=self._config,
            rule=rule,
        )
        generation, center, rate, agc, gain = self._config_snapshot()
        session.configure_device(rate)
        session.apply_config(generation, center, rate, agc, gain)
        session.enable_dc_correction()
        try:
            session.open_stream(sdr.SOAPY_SDR_CF32)
            activated_at = self._clock()
            session.refresh_facts(rate)
            session.refresh_gains()
            ranges = device.getFrequencyRange(sdr.SOAPY_SDR_RX, 0)
            frequency_range = (
                int(min(r.minimum() for r in ranges)),
                int(max(r.maximum() for r in ranges)),
            )
        except BaseException:
            session.close()
            raise
        with self._lock:
            self._source_epoch += 1
            self._stream_activated_at = activated_at
            self._first_sample_delay_s = None
            self._reader_stats.activate(self._stream_activated_at)
            self._frequency_range = frequency_range
            self._facts, self._gains = session.facts, session.gains
        return session

    def _config_snapshot(self) -> tuple[int, int | None, int, bool, float | None]:
        """Generation, centre (``None`` until first request), rate, AGC, gain."""
        with self._lock:
            center = self._center_freq if self._center_requested else None
            return (
                self._config_generation,
                center,
                self._sample_rate,
                self._agc,
                self._gain_db,
            )

    def _stream_loop(self, session: _SoapySession) -> bool:
        """Read blocks until stopped or a device error; returns liveness."""
        sdr = self._sdr
        saw_live_read = False
        pending_overflow = False
        source_epoch = self._source_epoch
        next_gain_read_at = self._clock() + IqLevelMeter.WINDOW_S
        while not self._stop.is_set():
            generation, center, rate, agc, gain = self._config_snapshot()
            if session.apply_config(generation, center, rate, agc, gain):
                session.refresh_facts(rate)
                with self._lock:
                    self._facts = session.facts
                    self._levels = IqLevelMeter()

            read_size = min(self._block_size, max(1, int(rate * 0.02)))
            result = session.read(self._buffer, read_size, self._read_timeout_us)
            ret = result.ret
            if ret == sdr.SOAPY_SDR_TIMEOUT or ret == 0:
                saw_live_read = True
                continue
            if ret == sdr.SOAPY_SDR_OVERFLOW:
                saw_live_read = True
                pending_overflow = True
                self._reader_stats.overflow()
                continue
            if ret < 0:
                raise RuntimeError(f"readStream returned {ret}")
            saw_live_read = True

            now = self._clock()
            if now >= next_gain_read_at:
                session.refresh_gains()
                next_gain_read_at = now + IqLevelMeter.WINDOW_S
            with self._lock:
                self._gains = session.gains
                self._failure_reason = None
                self._failure_detail = None
                if (
                    self._first_sample_delay_s is None
                    and self._stream_activated_at is not None
                ):
                    self._first_sample_delay_s = now - self._stream_activated_at
                    self._startup_high_water_s = max(
                        self._startup_high_water_s, self._first_sample_delay_s
                    )

            self._reader_stats.read(now, ret)
            block = IqBlock(
                samples=self._buffer[:ret].copy(),
                center_freq_hz=center or 0,
                sample_rate_hz=rate,
                timestamp_s=now,
                overflow=pending_overflow,
                source_epoch=source_epoch,
            )
            pending_overflow = False
            self._levels.read(block)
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

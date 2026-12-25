"""Tests for rigplane.sdr.soapy_source — SoapyIqSource (MOR-3155).

Fake ``SoapySDR`` module in ``sys.modules``; no install or hardware.
"""

from __future__ import annotations

import importlib
import logging
import sys
import threading
import types
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import numpy as np
import pytest

from rigplane.sdr import IqBlock, IqSource, soapy_source
from rigplane.sdr.soapy_source import SoapyIqSource
from rigplane.sdr.types import IqSourceFacts, SdrConfig
from rigplane.testing.timing import wait_until

_FIXED_CLOCK_S = 4242.0


class _FakeRange:
    def __init__(self, low: float, high: float) -> None:
        self._low = low
        self._high = high

    def minimum(self) -> float:
        return self._low

    def maximum(self) -> float:
        return self._high


class _FakeStreamResult:
    def __init__(self, ret: int) -> None:
        self.ret = ret
        self.flags = 0
        self.timeNs = 0


class _FakeDevice:
    """Scriptable SoapySDR.Device double; records every call."""

    def __init__(self, harness: _FakeSoapyHarness, args: dict[str, str]) -> None:
        self._harness = harness
        self.args = args
        self.stream = object()
        self.rate = 0
        self.dc_mode = False
        attempt = harness.begin_device_attempt()
        harness.record("Device", args)
        if attempt in harness.failing_device_attempts:
            raise RuntimeError(f"no device on attempt {attempt}")
        with harness.lock:
            harness.devices.append(self)

    def _record(self, name: str, *call_args: Any) -> None:
        self._harness.record(name, *call_args)

    def writeSetting(self, key: str, value: str) -> None:
        self._record("writeSetting", key, value)

    def getDriverKey(self) -> str:
        self._record("getDriverKey")
        return self._harness.driver_key

    def setSampleRate(self, direction: int, channel: int, rate: int) -> None:
        self.rate = rate
        self._record("setSampleRate", direction, channel, rate)

    def getBandwidth(self, direction: int, channel: int) -> float:
        self._record("getBandwidth", direction, channel)
        if not self._harness.measured_bandwidth:
            return 0.0
        # IF values measured over SoapyRemote at each input-rate threshold.
        return next(
            bw
            for limit, bw in (
                (300_000, 200_000),
                (600_000, 300_000),
                (1_536_000, 600_000),
                (5_000_000, 1_536_000),
                (6_000_000, 5_000_000),
                (7_000_000, 6_000_000),
                (8_000_000, 7_000_000),
                (float("inf"), 8_000_000),
            )
            if self.rate < limit
        )

    def listAntennas(self, direction: int, channel: int) -> tuple[str, ...]:
        self._record("listAntennas", direction, channel)
        return self._harness.antennas

    def setAntenna(self, direction: int, channel: int, name: str) -> None:
        self._record("setAntenna", direction, channel, name)

    def hasDCOffsetMode(self, direction: int, channel: int) -> bool:
        self._record("hasDCOffsetMode", direction, channel)
        return self._harness.dc_supported

    def setDCOffsetMode(self, direction: int, channel: int, mode: bool) -> None:
        self._record("setDCOffsetMode", direction, channel, mode)
        self.dc_mode = mode and self._harness.dc_accepts_enable

    def getDCOffsetMode(self, direction: int, channel: int) -> bool:
        self._record("getDCOffsetMode", direction, channel)
        return self.dc_mode

    def listGains(self, direction: int, channel: int) -> tuple[str, ...]:
        self._record("listGains", direction, channel)
        return tuple(self._harness.gains)

    def getGain(self, direction: int, channel: int, name: str) -> float:
        self._record("getGain", direction, channel, name)
        return self._harness.gains[name]

    def setGainMode(self, direction: int, channel: int, automatic: bool) -> None:
        self._record("setGainMode", direction, channel, automatic)

    def setGain(self, direction: int, channel: int, gain: float) -> None:
        self._record("setGain", direction, channel, gain)

    def setFrequencyCorrection(self, direction: int, channel: int, ppm: float) -> None:
        self._record("setFrequencyCorrection", direction, channel, ppm)
        if not self._harness.ppm_supported:
            raise RuntimeError("setFrequencyCorrection not supported")

    def setFrequency(self, direction: int, channel: int, frequency: float) -> None:
        self._record("setFrequency", direction, channel, frequency)

    def setupStream(self, direction: int, fmt: int, channels: Any, kwargs: Any) -> Any:
        self._record("setupStream", direction, fmt, channels, kwargs)
        return self.stream

    def activateStream(self, stream: Any) -> None:
        self._record("activateStream", stream)

    def deactivateStream(self, stream: Any) -> None:
        self._record("deactivateStream", stream)

    def closeStream(self, stream: Any) -> None:
        self._record("closeStream", stream)

    def getFrequencyRange(self, direction: int, channel: int) -> list[_FakeRange]:
        self._record("getFrequencyRange", direction, channel)
        return [_FakeRange(low, high) for low, high in self._harness.frequency_ranges]

    def readStream(
        self, stream: Any, buffs: list[Any], num_elems: int, timeoutUs: int
    ) -> _FakeStreamResult:
        with self._harness.lock:
            self._harness.reads.append((num_elems, timeoutUs))
            script = self._harness.read_script
            item = script.pop(0) if script else num_elems
        if isinstance(item, Exception):
            raise item
        if item > 0:
            with self._harness.lock:
                value = self._harness.sample_value
                if value is None:
                    value = complex(self._harness.ok_reads)
                self._harness.ok_reads += 1
            buffs[0][:item] = value
        return _FakeStreamResult(item)


class _FakeSoapyHarness:
    """Owns the fake module, the call log, and the read script."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[tuple[Any, ...]] = []
        self.devices: list[_FakeDevice] = []
        self._device_attempts = 0
        self.failing_device_attempts: set[int] = set()
        self.reads: list[tuple[int, int]] = []
        self.read_script: list[Any] = []
        self.ok_reads = 0
        self.sleeps: list[float] = []
        self.frequency_ranges = [(24_000_000.0, 1_766_000_000.0)]
        self.ppm_supported = True
        self.driver_key = ""
        self.measured_bandwidth = False
        self.dc_supported = False
        self.dc_accepts_enable = True
        self.antennas: tuple[str, ...] = ()
        self.gains: dict[str, float] = {}
        self.sample_value: complex | None = None

    def record(self, name: str, *call_args: Any) -> None:
        with self.lock:
            self.calls.append((name, *call_args))

    def named(self, name: str) -> list[tuple[Any, ...]]:
        with self.lock:
            return [call for call in self.calls if call[0] == name]

    def names(self) -> list[str]:
        with self.lock:
            return [call[0] for call in self.calls]

    def begin_device_attempt(self) -> int:
        with self.lock:
            attempt = self._device_attempts
            self._device_attempts += 1
            return attempt

    def device_count(self) -> int:
        with self.lock:
            return len(self.devices)

    def attempts(self) -> int:
        with self.lock:
            return self._device_attempts

    def kwargs_from_string(self, markup: str) -> dict[str, str]:
        self.record("KwargsFromString", markup)
        result: dict[str, str] = {}
        for part in markup.split(","):
            key, sep, value = part.strip().partition("=")
            if key:
                result[key.strip()] = value.strip() if sep else ""
        return result

    def device(self, args: dict[str, str]) -> _FakeDevice:
        return _FakeDevice(self, args)

    def fake_sleep(self, seconds: float) -> None:
        with self.lock:
            self.sleeps.append(seconds)

    def install(self) -> types.ModuleType:
        module = types.ModuleType("SoapySDR")
        module.SOAPY_SDR_TX = 0
        module.SOAPY_SDR_RX = 1
        module.SOAPY_SDR_CF32 = 0
        module.SOAPY_SDR_TIMEOUT = -1
        module.SOAPY_SDR_STREAM_ERROR = -2
        module.SOAPY_SDR_OVERFLOW = -4
        module.KwargsFromString = self.kwargs_from_string
        module.Device = self.device
        return module


@contextmanager
def _soapy_module(module: types.ModuleType | None) -> Iterator[None]:
    saved = sys.modules.get("SoapySDR")
    sys.modules["SoapySDR"] = module
    try:
        yield
    finally:
        if saved is None:
            sys.modules.pop("SoapySDR", None)
        else:
            sys.modules["SoapySDR"] = saved


@pytest.fixture
def soapy() -> Iterator[_FakeSoapyHarness]:
    harness = _FakeSoapyHarness()
    with _soapy_module(harness.install()):
        yield harness


class _Collector:
    def __init__(self) -> None:
        self.blocks: list[IqBlock] = []
        self.threads: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, block: IqBlock) -> None:
        with self._lock:
            self.blocks.append(block)
            self.threads.append(threading.current_thread().name)

    def wait_for(self, n_blocks: int) -> list[IqBlock]:
        wait_until(lambda: len(self.blocks) >= n_blocks)
        with self._lock:
            return list(self.blocks)


def _make_source(
    harness: _FakeSoapyHarness,
    *,
    block_size: int = 1024,
    read_timeout_us: int = 100_000,
    device_args: str = "driver=remote,remote=127.0.0.1",
    **config_kwargs: Any,
) -> SoapyIqSource:
    config = SdrConfig(device_args=device_args, **config_kwargs)
    return SoapyIqSource(
        config,
        block_size=block_size,
        read_timeout_us=read_timeout_us,
        clock=lambda: _FIXED_CLOCK_S,
        sleep=harness.fake_sleep,
    )


def test_facts_are_independent_without_opening_device(
    soapy: _FakeSoapyHarness,
) -> None:
    source = _make_source(soapy)

    assert source.facts.tuning == "independent"
    assert source.facts == IqSourceFacts()
    assert source.is_open is False


@pytest.mark.parametrize(
    ("device_args", "driver_key", "has_rule"),
    [
        ("driver=sdrplay", "", True),
        ("driver=remote,remote:driver=sdrplay", "", True),
        ("driver=remote,remote=127.0.0.1", "SDRplay", True),
        ("driver=remote,remote=127.0.0.1,remote:driver=sdrplay", "SDRplay", True),
        ("driver=remote,remote=127.0.0.1,remote:driver=sdrplay", "other", False),
    ],
)
def test_live_bandwidth_and_dc_facts_follow_rate(
    soapy, device_args, driver_key, has_rule
):
    soapy.driver_key = driver_key
    soapy.measured_bandwidth = soapy.dc_supported = True
    source = _make_source(
        soapy,
        device_args=device_args,
        sample_rate_hz=2_000_000,
        agc_setpoint_dbfs=-30.0 if has_rule else None,
    )
    assert source.facts == IqSourceFacts()
    source.open()
    try:
        for rate, bandwidth, blank in (
            (2_000_000, 1_536_000, 500),
            (6_000_000, 6_000_000, 2000),
            (4_000_000, 1_536_000, None),
        ):
            source.set_sample_rate(rate)
            expected = IqSourceFacts(
                usable_bandwidth_hz=bandwidth,
                dc_correction=True,
                dc_blank_hz=blank if has_rule else None,
            )
            wait_until(lambda: source.facts == expected)
        assert soapy.named("writeSetting") == (
            [("writeSetting", "agc_setpoint", "-30")] if has_rule else []
        )
        assert soapy.names().index("setDCOffsetMode") < soapy.names().index(
            "setupStream"
        )
    finally:
        source.close()


@pytest.mark.parametrize(("supported", "confirmed"), [(False, None), (True, False)])
def test_unconfirmed_dc_uses_default_blank(soapy, supported, confirmed):
    soapy.measured_bandwidth = True
    soapy.dc_supported = supported
    soapy.dc_accepts_enable = False
    source = _make_source(soapy, device_args="driver=sdrplay", sample_rate_hz=2_000_000)
    source.open()
    try:
        wait_until(lambda: source.facts.usable_bandwidth_hz == 1_536_000)
        assert source.facts.dc_correction is confirmed
        assert source.facts.dc_blank_hz is None
        assert bool(soapy.named("setDCOffsetMode")) is supported
    finally:
        source.close()


def test_typed_open_settings_win_once_and_expose_antennas(soapy, caplog):
    from rigplane.sdr.runtime import parse_iq_source_spec
    from rigplane.sdr.types import SoapySourceSpec

    soapy.antennas = ("Antenna A", "Antenna B")
    params = {
        "device_args": "driver=remote,remote:driver=sdrplay",
        "antenna": "Antenna B",
        "agc": False,
        "gain_db": 28.0,
        "agc_setpoint_dbfs": -30.0,
        "extra_settings": {"antenna": "Antenna A", "agc_setpoint": "-50", "other": "1"},
    }
    spec = parse_iq_source_spec("soapy", params)
    assert isinstance(spec, SoapySourceSpec)
    source = SoapyIqSource(spec.config)
    source.open()
    try:
        wait_until(lambda: source.stream_activated_at is not None)
        assert source.facts.antennas == soapy.antennas
        assert soapy.named("setAntenna") == [("setAntenna", 1, 0, "Antenna B")]
        assert soapy.names().index("setAntenna") < soapy.names().index("setupStream")
        assert soapy.named("setGainMode") == [("setGainMode", 1, 0, False)]
        assert soapy.named("setGain") == [("setGain", 1, 0, 28.0)]
        source.set_sample_rate(2_000_000)
        wait_until(lambda: len(soapy.named("setSampleRate")) == 2)
        assert soapy.named("writeSetting") == [
            ("writeSetting", "other", "1"),
            ("writeSetting", "agc_setpoint", "-30"),
        ]
        assert {
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
        } >= {
            "Typed IQ configuration overrides extra_settings['antenna']",
            "Typed IQ configuration overrides extra_settings['agc_setpoint']",
        }
    finally:
        source.close()


def test_reader_levels_are_sample_weighted_and_roll(soapy):
    soapy.gains = {"RFGR": 4.0, "IFGR": 34.0}
    soapy.sample_value = -1j
    soapy.read_script = [8, 4, 8]
    clock = 0.0
    snapshots = []
    source = SoapyIqSource(
        SdrConfig(device_args="driver=fake"), block_size=8, clock=lambda: clock
    )

    def inspect_block(_block):
        nonlocal clock
        snapshots.append(source.source_stats().levels)
        soapy.sample_value = 0j
        soapy.gains["IFGR"] = 30.0
        clock += 0.5
        if len(snapshots) == 4:
            source._stop.set()

    source.on_block(inspect_block)
    source.open()
    try:
        wait_until(lambda: source._stop.is_set())
        high, mixed, silent, next_block = snapshots
        assert high.gains == mixed.gains == {"RFGR": 4.0, "IFGR": 34.0}
        assert high.clip_pct == 100 and high.rms_dbfs == 0
        assert mixed.clip_pct == pytest.approx(100 * 8 / 12)
        assert mixed.rms_dbfs == pytest.approx(-1.76091259)
        assert silent.clip_pct == 0 and silent.rms_dbfs == -160
        assert silent.gains == next_block.gains == {"RFGR": 4.0, "IFGR": 30.0}
        assert (
            soapy.named("getGain")
            == [
                ("getGain", 1, 0, "RFGR"),
                ("getGain", 1, 0, "IFGR"),
            ]
            * 2
        )
        assert soapy.device_count() == len(soapy.named("setGainMode")) == 1
        assert not soapy.named("setFrequency")
    finally:
        source.close()
    assert source.source_stats().levels is None


def test_soapy_implements_optional_measurement_contracts(soapy: _FakeSoapyHarness):
    from rigplane.sdr.protocol import IqSourceStats, IqStartupTiming

    source = _make_source(soapy)
    assert isinstance(source, IqStartupTiming)
    assert isinstance(source, IqSourceStats)
    assert source.stream_activated_at is None
    assert source.startup_high_water_s == 0
    assert source.source_stats().time_to_first_sample_s is None


def test_imports_without_soapysdr_and_construction_raises() -> None:
    with _soapy_module(None):
        assert importlib.import_module("rigplane")
        assert importlib.import_module("rigplane.sdr")
        module = importlib.import_module("rigplane.sdr.soapy_source")
        with pytest.raises(ImportError) as excinfo:
            module.SoapyIqSource(SdrConfig(device_args="driver=rtlsdr"))
        message = str(excinfo.value)
        assert "rigplane[sdr]" in message
        assert "python3-soapysdr" in message


@pytest.mark.parametrize(
    ("gain_db", "agc"),
    [(None, True), (19.5, False)],
)
def test_open_configure_call_sequence_and_blocks(
    soapy: _FakeSoapyHarness, gain_db: float | None, agc: bool
) -> None:
    collector = _Collector()
    source = _make_source(
        soapy,
        gain_db=gain_db,
        sample_rate_hz=2_400_000,
        extra_settings={"direct_samp": "2"},
    )
    assert isinstance(source, IqSource)
    source.set_center_freq(7_100_000)
    source.on_block(collector)
    source.open()
    try:
        blocks = collector.wait_for(2)
    finally:
        source.close()

    expected = [
        "KwargsFromString",
        "Device",
        "getDriverKey",
        "listAntennas",
        "writeSetting",
        "setSampleRate",
        "setGainMode",
        *([] if agc else ["setGain"]),
        "setFrequency",
        "hasDCOffsetMode",
        "setupStream",
        "activateStream",
        "getBandwidth",
        "listGains",
        "getFrequencyRange",
    ]
    names = soapy.names()
    assert names[: len(expected)] == expected
    assert "setFrequencyCorrection" not in names
    assert not soapy.named("setAntenna")

    device = soapy.devices[0]
    assert device.args == {"driver": "remote", "remote": "127.0.0.1"}
    assert soapy.named("writeSetting") == [("writeSetting", "direct_samp", "2")]
    assert soapy.named("setSampleRate") == [("setSampleRate", 1, 0, 2_400_000)]
    assert soapy.named("setGainMode") == [("setGainMode", 1, 0, agc)]
    assert soapy.named("setGain") == ([] if agc else [("setGain", 1, 0, 19.5)])
    assert soapy.named("setFrequency") == [("setFrequency", 1, 0, 7_100_000)]
    assert soapy.named("setupStream") == [("setupStream", 1, 0, [0], {})]
    assert soapy.named("activateStream") == [("activateStream", device.stream)]
    assert soapy.named("deactivateStream") == [("deactivateStream", device.stream)]
    assert soapy.named("closeStream") == [("closeStream", device.stream)]

    first, second = blocks[0], blocks[1]
    assert first.samples.shape == (1024,)
    assert first.samples.dtype == np.complex64
    assert first.center_freq_hz == 7_100_000
    assert first.sample_rate_hz == 2_400_000
    assert first.timestamp_s == _FIXED_CLOCK_S
    assert np.all(first.samples == 0.0)
    assert np.all(second.samples == 1.0)
    assert set(collector.threads) == {"SoapyIqSource-reader"}


def test_no_tune_before_center_requested(soapy: _FakeSoapyHarness) -> None:
    collector = _Collector()
    source = _make_source(soapy, gain_db=19.5, sample_rate_hz=2_400_000)
    source.on_block(collector)
    source.open()
    try:
        blocks = collector.wait_for(1)
        source.set_center_freq(7_100_000)
        wait_until(lambda: bool(soapy.named("setFrequency")))
    finally:
        source.close()

    assert soapy.names()[: soapy.names().index("setupStream")] == [
        "KwargsFromString",
        "Device",
        "getDriverKey",
        "listAntennas",
        "setSampleRate",
        "setGainMode",
        "setGain",
        "hasDCOffsetMode",
    ]
    assert soapy.named("setFrequency") == [("setFrequency", 1, 0, 7_100_000)]
    assert blocks[0].center_freq_hz == 0


@pytest.mark.parametrize(
    ("ppm", "ppm_supported", "center", "expected_tune"),
    [
        (1.5, True, 7_100_000, 7_100_000),
        (2.0, False, 100_000_000, int(100_000_000 / (1.0 + 2.0e-6))),
    ],
)
def test_ppm_correction_paths(
    soapy: _FakeSoapyHarness,
    ppm: float,
    ppm_supported: bool,
    center: int,
    expected_tune: int,
) -> None:
    soapy.ppm_supported = ppm_supported
    collector = _Collector()
    source = _make_source(soapy, ppm=ppm)
    source.set_center_freq(center)
    source.on_block(collector)
    source.open()
    try:
        blocks = collector.wait_for(1)
    finally:
        source.close()

    assert soapy.named("setFrequencyCorrection") == [
        ("setFrequencyCorrection", 1, 0, ppm)
    ]
    assert soapy.named("setFrequency") == [("setFrequency", 1, 0, expected_tune)]
    assert blocks[0].center_freq_hz == center


def test_timeout_and_overflow_handling(soapy: _FakeSoapyHarness) -> None:
    soapy.read_script = [-1, -4]
    collector = _Collector()
    source = _make_source(soapy, read_timeout_us=250_000)
    source.on_block(collector)
    source.open()
    try:
        blocks = collector.wait_for(2)
    finally:
        source.close()

    assert blocks[0].overflow is True
    assert blocks[1].overflow is False
    assert soapy.device_count() == 1
    assert all(num == 1024 and timeout == 250_000 for num, timeout in soapy.reads)


def test_stream_error_reconnects_without_leaking_threads(
    soapy: _FakeSoapyHarness, caplog: pytest.LogCaptureFixture
) -> None:
    soapy.read_script = [-2]
    soapy.measured_bandwidth = True
    threads_before = threading.active_count()
    source = _make_source(soapy)
    with caplog.at_level(logging.WARNING, logger="rigplane.sdr.soapy_source"):
        source.open()
        try:
            wait_until(
                lambda: soapy.device_count() == 2 and source.failure_reason is None
            )
            assert source.facts.usable_bandwidth_hz == 1_536_000
            assert len(soapy.named("getBandwidth")) == 2
        finally:
            source.close()

    assert soapy.attempts() == 2
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "reconnecting" in record.message
    ]
    assert len(warnings) == 1
    assert threading.active_count() == threads_before
    assert not [
        thread
        for thread in threading.enumerate()
        if thread.name == "SoapyIqSource-reader"
    ]


def test_reconnect_backoff_after_device_error(
    soapy: _FakeSoapyHarness, caplog: pytest.LogCaptureFixture
) -> None:
    soapy.read_script = [1024, -4, RuntimeError("device unplugged"), 1024, 1024]
    soapy.failing_device_attempts = {1}
    collector = _Collector()
    source = _make_source(soapy)
    source.set_center_freq(14_100_000)
    source.on_block(collector)
    with caplog.at_level(logging.INFO, logger="rigplane.sdr.soapy_source"):
        source.open()
        try:
            collector.wait_for(2)
        finally:
            source.close()

    assert soapy.attempts() == 3
    assert soapy.device_count() == 2
    first, second = soapy.devices[0], soapy.devices[1]
    assert soapy.named("deactivateStream") == [
        ("deactivateStream", first.stream),
        ("deactivateStream", second.stream),
    ]
    assert soapy.named("closeStream") == [
        ("closeStream", first.stream),
        ("closeStream", second.stream),
    ]
    assert soapy.sleeps == [0.25] * 12

    blocks = collector.blocks
    assert len(blocks) >= 2
    assert np.all(blocks[0].samples == 0.0)
    assert np.all(blocks[1].samples == 1.0)
    assert blocks[0].source_epoch < blocks[1].source_epoch
    assert all(block.source_epoch == blocks[1].source_epoch for block in blocks[1:])
    assert blocks[0].sample_rate_hz == blocks[1].sample_rate_hz
    assert blocks[0].center_freq_hz == blocks[1].center_freq_hz
    assert not blocks[1].overflow

    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "reconnecting" in record.message
    ]
    recovered = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and "recovered" in record.message
    ]
    assert len(warnings) == 1
    assert len(recovered) == 1


def test_live_retune_and_gain_apply_to_device(soapy: _FakeSoapyHarness) -> None:
    collector = _Collector()
    source = _make_source(soapy, gain_db=None)
    source.on_block(collector)
    source.open()
    try:
        collector.wait_for(1)
        source.set_gain(29.0)
        source.set_center_freq(14_074_000)
        last = ("setFrequency", 1, 0, 14_074_000)
        wait_until(lambda: soapy.named("setFrequency")[-1:] == [last])
        # A block counted from the start of the test may predate the retune:
        # wait for one that carries the new frequency.
        wait_until(lambda: collector.blocks[-1].center_freq_hz == 14_074_000)
    finally:
        source.close()

    assert soapy.named("setGain")[-1] == ("setGain", 1, 0, 29.0)
    gain_modes = soapy.named("setGainMode")
    assert gain_modes[0] == ("setGainMode", 1, 0, True)
    assert gain_modes[-1] == ("setGainMode", 1, 0, False)


def test_clean_close_is_idempotent_and_quiet(
    soapy: _FakeSoapyHarness, caplog: pytest.LogCaptureFixture
) -> None:
    collector = _Collector()
    source = _make_source(soapy)
    source.on_block(collector)
    with caplog.at_level(logging.WARNING, logger="rigplane.sdr.soapy_source"):
        source.open()
        source.open()
        collector.wait_for(1)
        source.close()
        source.close()

    assert source.is_open is False
    device = soapy.devices[0]
    assert soapy.named("deactivateStream") == [("deactivateStream", device.stream)]
    assert soapy.named("closeStream") == [("closeStream", device.stream)]
    assert soapy.device_count() == 1
    assert soapy.attempts() == 1
    assert [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ] == []


def test_failed_reader_start_can_be_closed_and_reopened(soapy, monkeypatch):
    class FailedThread(threading.Thread):
        def start(self):
            raise RuntimeError("cannot start reader")

    source = _make_source(soapy)
    with monkeypatch.context() as patch:
        patch.setattr(
            soapy_source, "threading", types.SimpleNamespace(Thread=FailedThread)
        )
        with pytest.raises(RuntimeError, match="cannot start reader"):
            source.open()
    assert not source.is_open
    source.close()

    collector = _Collector()
    source.on_block(collector)
    source.open()
    try:
        assert collector.wait_for(1)[0].source_epoch == 1
    finally:
        source.close()


def test_close_retains_reader_on_join_timeout(soapy, monkeypatch):
    entered = threading.Event()
    resume = threading.Event()
    read = _FakeDevice.readStream

    def blocked_read(device, stream, buffs, num_elems, timeoutUs):
        entered.set()
        resume.wait()
        return read(device, stream, buffs, num_elems, timeoutUs)

    monkeypatch.setattr(_FakeDevice, "readStream", blocked_read)
    source = _make_source(soapy)
    source.open()
    try:
        wait_until(entered.is_set)
        with monkeypatch.context() as patch:
            patch.setattr(soapy_source, "_CLOSE_JOIN_TIMEOUT_S", 0)
            with pytest.raises(TimeoutError, match="reader did not stop"):
                source.close()
            assert source.is_open
            source.open()
            assert soapy.attempts() == 1
    finally:
        resume.set()
        source.close()
    assert not source.is_open
    assert len(soapy.named("closeStream")) == 1


def test_frequency_range_default_then_device(soapy: _FakeSoapyHarness) -> None:
    soapy.frequency_ranges = [
        (24_000_000.0, 1_766_000_000.0),
        (60_000_000.0, 2_400_000_000.0),
    ]
    source = _make_source(soapy)
    assert source.frequency_range_hz() == (0, 6_000_000_000)

    source.open()
    try:
        wait_until(lambda: source.frequency_range_hz() == (24_000_000, 2_400_000_000))
    finally:
        source.close()


@pytest.mark.parametrize(
    ("source_kwargs", "match"),
    [
        ({"block_size": 0}, "block_size"),
        ({"min_retry_s": 0.0}, "min_retry_s"),
        ({"min_retry_s": 1.0, "max_retry_s": 0.5}, "max_retry_s"),
    ],
)
def test_constructor_validates_arguments(
    soapy: _FakeSoapyHarness, source_kwargs: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        SoapyIqSource(
            SdrConfig(device_args="driver=remote"),
            sleep=soapy.fake_sleep,
            **source_kwargs,
        )


def test_callback_exception_does_not_kill_reader(
    soapy: _FakeSoapyHarness, caplog: pytest.LogCaptureFixture
) -> None:
    blocks: list[IqBlock] = []
    raise_once = True

    def flaky(block: IqBlock) -> None:
        nonlocal raise_once
        if raise_once:
            raise_once = False
            raise RuntimeError("consumer bug")
        blocks.append(block)

    source = _make_source(soapy)
    source.on_block(flaky)
    with caplog.at_level(logging.ERROR, logger="rigplane.sdr.soapy_source"):
        source.open()
        try:
            wait_until(lambda: len(blocks) >= 2)
        finally:
            source.close()

    assert soapy.device_count() == 1
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "on_block" in errors[0].message


@pytest.mark.parametrize(("rate", "expected"), [(250_000, 5_000), (2_000_000, 40_000)])
def test_read_size_tracks_sample_rate(
    soapy: _FakeSoapyHarness, rate: int, expected: int
) -> None:
    source = _make_source(soapy, block_size=65_536, sample_rate_hz=rate)
    collector = _Collector()
    source.on_block(collector)
    source.open()
    try:
        collector.wait_for(1)
        with soapy.lock:
            assert soapy.reads[0][0] == expected
    finally:
        source.close()

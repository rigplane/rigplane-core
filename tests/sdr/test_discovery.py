"""Registry discovery and device selection without live hardware."""

from __future__ import annotations

import asyncio
import errno
import json
import os
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.sdr import FakeIqSource, IqSourceFacts, SoapySourceSpec
from rigplane.sdr import runtime, soapy_source
from rigplane.sdr.descriptors import (
    IqDevicePath,
    IqKnownPath,
    IqParameter,
    IqProviderDiscovery,
    IqSourceDescriptor,
    SoapyDiscoveryRule,
    choose_device_paths,
)


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(runtime, "_SOURCE_KINDS", {})
    return runtime


def test_registered_kind_parses_typed_defaults_and_builds(registry):
    source = FakeIqSource()
    descriptor = IqSourceDescriptor(
        "fake", "Fake SDR", (IqParameter("rate", "integer", default=48_000, minimum=1),)
    )
    registry.register_source_kind(
        "fake",
        lambda spec: source,
        descriptor=descriptor,
        parse=lambda params: SimpleNamespace(kind="fake", **params),
    )
    assert registry.list_iq_source_descriptors() == (descriptor,)
    spec = registry.parse_iq_source_spec("fake", {})
    assert spec.rate == 48_000
    assert registry.build_source(spec) is source
    assert not source.is_open
    for data in ({"rate": True}, {"rate": "48000"}, {"rate": 0}, {"other": 1}):
        with pytest.raises(ValueError):
            registry.parse_iq_source_spec("fake", data)


def test_builtin_descriptors_and_parser():
    assert {item.kind for item in runtime.list_iq_source_descriptors()} == {"soapy"}
    assert {item.kind for item in runtime.list_iq_source_descriptors("xiegu_udp")} == {
        "soapy",
        "xiegu_udp",
    }
    spec = runtime.parse_iq_source_spec("soapy", {"device_args": "driver=test"})
    assert isinstance(spec, SoapySourceSpec)
    assert spec.config.sample_rate_hz == 2_400_000
    with pytest.raises(ValueError, match="ppm"):
        runtime.parse_iq_source_spec(
            "soapy", {"device_args": "test", "ppm": float("nan")}
        )
    with pytest.raises(ValueError, match="span"):
        runtime.parse_iq_source_spec(
            "soapy", {"device_args": "test", "span_hz": 2_000_000}
        )


def test_typed_parser_rejects_sample_rate_outside_native_range():
    with pytest.raises(ValueError, match="sample_rate_hz"):
        runtime.parse_iq_source_spec(
            "soapy", {"device_args": "test", "sample_rate_hz": 10**400, "span_hz": 1}
        )


def test_typed_parser_compares_large_spans_exactly():
    rate = 10**20 + 10
    span = 3 * rate // 5
    params = {"device_args": "test", "sample_rate_hz": rate, "span_hz": span}
    spec = runtime.parse_iq_source_spec("soapy", params)
    assert isinstance(spec, SoapySourceSpec)
    assert spec.config.span_hz == span
    with pytest.raises(ValueError, match="span"):
        runtime.parse_iq_source_spec("soapy", {**params, "span_hz": span + 1})


@dataclass(frozen=True)
class _AudioSpec:
    input: str
    kind: str = "audio"


@dataclass(frozen=True)
class _DriverSpec:
    serial: str
    sample_rate_hz: int = 384_000
    kind: str = "sdr"


def _register_audio(registry, *, discover=None):
    registry.register_source_kind(
        "audio",
        lambda spec: FakeIqSource(),
        descriptor=IqSourceDescriptor(
            "audio", "Audio I/Q", (IqParameter("input", "string", required=True),)
        ),
        parse=lambda params: _AudioSpec(**params),
        discover=discover,
    )


def _register_driver(registry, *, discover=None):
    registry.register_source_kind(
        "sdr",
        lambda spec: FakeIqSource(),
        descriptor=IqSourceDescriptor(
            "sdr",
            "SDR",
            (
                IqParameter("serial", "string", required=True),
                IqParameter("sample_rate_hz", "integer", default=384_000, minimum=1),
            ),
        ),
        parse=lambda params: _DriverSpec(**params),
        discover=discover,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["empty", "busy"])
async def test_provider_available_with_empty_or_busy_scan(registry, state):
    async def probe(_params):
        return IqProviderDiscovery("available", state)

    def factory(_spec):
        pytest.fail("discovery must not build a source")

    registry.register_source_kind("fake", factory, discover=probe)
    result = await registry.discover_iq_sources()
    assert result.providers["fake"] == IqProviderDiscovery("available", state)
    assert result.sources == ()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_discovery_deadline_keeps_other_provider_results(registry, virtual_clock):
    cancelled = asyncio.Event()

    async def blocked(_params):
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async def fast(_params):
        return IqProviderDiscovery("available", "empty")

    registry.register_source_kind(
        "blocked", lambda spec: FakeIqSource(), discover=blocked
    )
    registry.register_source_kind("fast", lambda spec: FakeIqSource(), discover=fast)
    pending = asyncio.create_task(registry.discover_iq_sources(timeout_s=1.0))
    await virtual_clock.elapse(1.0)
    result = await pending
    assert result.providers["blocked"].state == "timeout"
    assert result.providers["fast"].state == "empty"
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_discovery_chooses_known_device_path_and_honours_user_mark(registry):
    async def probe(_params):
        return IqProviderDiscovery(
            "available", "found" if driver_paths else "empty", driver_paths
        )

    driver = IqDevicePath(
        "sdr",
        "Named SDR",
        {"serial": "001", "sample_rate_hz": 384_000},
        sample_rate_hz=384_000,
        serial="001",
    )
    driver_paths = (driver,)
    audio = IqDevicePath(
        "audio",
        "USB IQ",
        {"input": "usb"},
        capabilities=IqSourceFacts(tuning="slaved"),
        physical_id="usb:001",
        serial="001",
        requires_identification=True,
    )
    generic = IqDevicePath(
        "audio", "Stereo input", {"input": "line"}, requires_identification=True
    )
    marked = IqDevicePath(
        "audio",
        "I/Q input from the radio",
        {"input": "line2"},
        requires_identification=True,
        user_marked=True,
    )
    facts = (
        IqKnownPath("sdr", "Named SDR", 100, "Full-rate driver", 384_000, model="demo"),
        IqKnownPath(
            "audio",
            "USB IQ",
            10,
            "Sound-card compatibility mode",
            192_000,
            model="demo",
        ),
    )
    _register_driver(registry, discover=probe)
    _register_audio(registry)
    result = await registry.discover_iq_sources(
        extra_paths=(audio, generic, marked),
        known_paths=facts,
    )
    picked, manual = result.sources
    assert picked.kind == "sdr"
    assert picked.label == "Named SDR"
    assert picked.path == {"serial": "001", "sample_rate_hz": 384_000}
    assert picked.sample_rate_hz == 384_000
    assert picked.reason == "Full-rate driver"
    assert manual.label == "I/Q input from the radio"
    assert manual.reason == "Marked as I/Q by the user"

    driver_paths = ()
    fallback = await registry.discover_iq_sources(
        extra_paths=(audio,), known_paths=facts
    )
    [picked] = fallback.sources
    assert picked.kind == "audio"
    assert picked.capabilities.tuning == "slaved"
    assert picked.sample_rate_hz == 192_000
    assert picked.reason == "Sound-card compatibility mode"
    assert registry.parse_iq_source_spec(picked.kind, picked.path) == _AudioSpec("usb")


@pytest.mark.asyncio
async def test_same_model_with_different_serials_yields_two_devices(registry):
    _register_driver(registry)
    _register_audio(registry)
    paths = (
        IqDevicePath("sdr", "Device", {"serial": "A"}, serial="A"),
        IqDevicePath("audio", "USB Audio", {"input": "usb"}, serial="B"),
    )
    facts = (
        IqKnownPath("sdr", "Device", 100, "Full-rate driver", model="demo"),
        IqKnownPath("audio", "USB Audio", 10, "Sound-card mode", model="demo"),
    )
    result = await registry.discover_iq_sources(extra_paths=paths, known_paths=facts)
    assert [source.kind for source in result.sources] == ["sdr", "audio"]


async def test_discovery_validates_candidates_before_ranking(registry):
    invalid = IqDevicePath(
        "sdr", "Preferred", {"serial": "A", "sample_rate_hz": 0}, physical_id="usb:A"
    )
    unregistered = IqDevicePath("other", "Unknown", {})
    fallback = IqDevicePath("audio", "Alternate", {"input": "usb"}, physical_id="usb:A")

    async def discover(_params):
        return IqProviderDiscovery(
            "available", "found", (invalid, fallback, unregistered)
        )

    _register_driver(registry, discover=discover)
    _register_audio(registry)
    result = await registry.discover_iq_sources(
        extra_paths=(fallback, unregistered),
        known_paths=(IqKnownPath("sdr", "Preferred", 100, "Preferred path"),),
    )
    assert result.providers["sdr"].paths == ()
    assert result.providers["sdr"].state == "error"
    [picked] = result.sources
    assert registry.parse_iq_source_spec(picked.kind, picked.path) == _AudioSpec("usb")


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("crash", [False, True])
async def test_soapy_discovery_subprocess_command(monkeypatch, frozen, crash):
    commands = []

    async def communicate(data):
        _, _, root = json.loads(data)
        if not crash:
            from pathlib import Path

            Path(root, "result.json").write_text(
                json.dumps(
                    {
                        "availability": "available",
                        "state": "empty",
                        "paths": [],
                        "reason": None,
                    }
                ),
                encoding="utf-8",
            )

    async def spawn(*args, **_kwargs):
        commands.append(args)
        return SimpleNamespace(communicate=communicate, returncode=1 if crash else 0)

    monkeypatch.setattr(soapy_source.sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    result = await soapy_source.discover_soapy({})
    assert commands[0][0] == soapy_source.sys.executable
    assert commands[0][1] == ("--internal-soapy-discovery" if frozen else "-c")
    assert result == (
        IqProviderDiscovery("unknown", "error")
        if crash
        else IqProviderDiscovery("available", "empty")
    )


def test_internal_soapy_discovery_cli_dispatch(monkeypatch):
    from rigplane import cli

    calls = []
    monkeypatch.setattr(
        soapy_source.sys, "argv", ["rigplane", "--internal-soapy-discovery"]
    )
    monkeypatch.setattr(soapy_source, "_discovery_main", lambda: calls.append(True))
    cli.main()
    assert calls == [True]


@pytest.mark.parametrize(
    ("exc", "availability"),
    [
        (ModuleNotFoundError(name="SoapySDR"), "binding_missing"),
        (ModuleNotFoundError(name="_SoapySDR"), "native_loader_failed"),
        (OSError("native library missing"), "native_loader_failed"),
    ],
)
def test_soapy_loader_failure(monkeypatch, exc, availability):
    def fail(_name):
        raise exc

    monkeypatch.setattr(soapy_source, "import_module", fail)
    assert soapy_source._inspect_soapy("") == IqProviderDiscovery(
        availability, "not_probed"
    )


@pytest.mark.parametrize(
    ("registrations", "availability", "state"),
    [
        ({"other": ""}, "module_missing", "not_probed"),
        ({"test": "ABI mismatch"}, "native_loader_failed", "not_probed"),
        ({"test": ""}, "available", "empty"),
    ],
)
def test_soapy_uses_native_module_search(
    monkeypatch, registrations, availability, state
):
    def enumerate_(args):
        assert args == {"driver": "test"}
        return []

    _fake_soapy(monkeypatch, registrations, enumerate_)
    assert soapy_source._inspect_soapy("driver=test") == IqProviderDiscovery(
        availability, state
    )


def _fake_soapy(monkeypatch, registrations, enumerate_):
    class Kwargs(dict):
        pass

    def kwargs_to_string(args):
        if not isinstance(args, Kwargs):
            raise TypeError(
                "in method 'KwargsToString', argument 1 of type 'SoapySDR::Kwargs const &'"
            )
        return ",".join(f"{key}={value}" for key, value in args.items())

    def loader_result(path):
        assert path == "/effective/module"
        return registrations

    monkeypatch.setattr(
        soapy_source,
        "import_module",
        lambda name: SimpleNamespace(
            listModules=lambda: ["/effective/module"],
            loadModule=lambda _path: "",
            getLoaderResult=loader_result,
            Device=SimpleNamespace(
                enumerate=lambda args: [Kwargs(row) for row in enumerate_(args)]
            ),
            Kwargs=Kwargs,
            KwargsFromString=lambda args: Kwargs(
                pair.strip().split("=", 1) for pair in args.split(",") if pair
            ),
            KwargsToString=kwargs_to_string,
        ),
    )


def test_soapy_discovery_ranks_aliases_declared_in_metadata(monkeypatch):
    rule = SoapyDiscoveryRule(
        {"driver": "example"},
        "two-rx",
        "example:two-rx",
        "Example Receiver",
        0,
        "path",
        {"preferred": 5},
    )
    monkeypatch.setattr(soapy_source, "SOAPY_DISCOVERY_RULES", (rule,))
    _fake_soapy(
        monkeypatch,
        {"example": ""},
        lambda _: [
            dict(driver="example", label="Two-RX", serial="42", path=path)
            for path in ("alternate", "preferred")
        ],
    )
    discovery = soapy_source._inspect_soapy("driver=example")
    assert len(discovery.paths) == 2
    (selected,) = choose_device_paths(discovery.paths, ())
    spec = runtime.parse_iq_source_spec(selected.kind, selected.path)
    assert isinstance(spec, SoapySourceSpec)
    assert selected.label == "Example Receiver (42)"
    assert "path=preferred" in spec.config.device_args.split(",")


def test_soapy_reports_busy_when_enumeration_exposes_it(monkeypatch):
    def busy(_args: Any):
        raise OSError(errno.EBUSY, "device in use")

    _fake_soapy(monkeypatch, {"test": ""}, busy)
    assert soapy_source._inspect_soapy("driver=test") == IqProviderDiscovery(
        "available", "busy"
    )


def test_soapy_retains_names_and_device_arguments(monkeypatch):
    _fake_soapy(
        monkeypatch,
        {"test": ""},
        lambda args: [
            {"driver": "test", "serial": "001", "label": "Soapy Name, #1"},
        ],
    )
    assert soapy_source._inspect_soapy("driver=test") == IqProviderDiscovery(
        "available",
        "found",
        (
            IqDevicePath(
                "soapy",
                "Soapy Name, #1",
                {"device_args": "driver=test,serial=001"},
                serial="001",
            ),
        ),
    )


def test_soapy_picks_one_single_tuner_path_per_remote_rspduo(monkeypatch):
    primary = "tcp://192.0.2.1:55132"
    alternate = "tcp://192.0.2.1:55133"
    paths = (
        (primary, "A", ("DT", "MA")),
        (primary, "B", ("DT", "MA", "ST")),
        (alternate, "A", ("DT", "MA", "ST")),
    )
    _fake_soapy(
        monkeypatch,
        {"remote": ""},
        lambda _args: [
            {
                "driver": "remote",
                "remote:driver": "sdrplay",
                "remote": endpoint,
                "serial": serial,
                "mode": mode,
                "label": f"SDRplay {serial} RSPduo ({mode})",
            }
            for endpoint, serial, modes in paths
            for mode in modes
        ],
    )
    discovery = soapy_source._inspect_soapy("driver=remote")
    sources = choose_device_paths(discovery.paths, ())
    assert {source.label for source in sources} == {
        "Remote SDRplay RSPduo (A)",
        "Remote SDRplay RSPduo (B)",
    }
    for (endpoint, serial), source in zip(
        ((alternate, "A"), (primary, "B")), sources, strict=True
    ):
        spec = runtime.parse_iq_source_spec(source.kind, source.path)
        assert isinstance(spec, SoapySourceSpec)
        args = dict(part.split("=", 1) for part in spec.config.device_args.split(","))
        assert args["remote"] == endpoint
        assert args["serial"] == serial
        assert args["mode"] == "ST"


@pytest.fixture
def sdrplay_binding(tmp_path, monkeypatch):
    (tmp_path / "SoapySDR.py").write_text(
        """
import os

scenario = os.environ["TEST_SOAPY_SCENARIO"]

def listModules():
    return ["/effective/modules/libsdrPlaySupport.so"]

def loadModule(path):
    if scenario == "missing_api":
        return f"dlopen({path}): Library not loaded: /usr/local/lib/libsdrplay_api.so"
    return ""

def getLoaderResult(path):
    return {} if scenario == "missing_api" else {"sdrplay": ""}

class Kwargs(dict):
    pass

def KwargsFromString(args):
    return Kwargs(pair.split("=", 1) for pair in args.split(",") if pair)

def KwargsToString(args):
    if not isinstance(args, Kwargs):
        raise TypeError("in method 'KwargsToString', argument 1 of type 'SoapySDR::Kwargs const &'")
    return ",".join(f"{key}={value}" for key, value in args.items())

class Device:
    @staticmethod
    def enumerate(args):
        if scenario == "stopped_api":
            os.write(2, b"[ERROR] SoapySDR::Device::enumerate(sdrplay) "
                        b"sdrplay_api_Open() failed: sdrplay_api_ServiceNotResponding\\n")
        if scenario != "devices":
            return []
        return [Kwargs(driver="sdrplay", serial=serial, mode=mode,
                       label=f"SDRplay {serial} RSPduo ({mode})")
                for serial in ("A", "B") for mode in ("DT", "MA", "ST")]
""",
        encoding="utf-8",
    )
    pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH", str(tmp_path) + (os.pathsep + pythonpath if pythonpath else "")
    )
    monkeypatch.setenv("TEST_SOAPY_SCENARIO", "devices")


async def test_soapy_picks_one_single_tuner_path_per_rspduo(sdrplay_binding):
    result = await runtime.discover_iq_sources(
        params_by_kind={
            "soapy": {"device_args": "driver=sdrplay", "sample_rate_hz": 2_000_000}
        }
    )
    assert len(result.sources) == 2
    assert len({source.label for source in result.sources}) == 2
    for serial, source in zip(("A", "B"), result.sources, strict=True):
        spec = runtime.parse_iq_source_spec(source.kind, source.path)
        assert isinstance(spec, SoapySourceSpec)
        assert spec.config.sample_rate_hz == source.sample_rate_hz == 2_000_000
        args = dict(part.split("=", 1) for part in spec.config.device_args.split(","))
        assert args["serial"] == serial
        assert args["mode"] == "ST"


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("missing_api", ("native_loader_failed", "not_probed", "vendor_api_missing")),
        ("stopped_api", ("available", "error", "vendor_api_unavailable")),
        ("unplugged", ("available", "empty", None)),
    ],
)
async def test_soapy_probe_reports_api_evidence(
    sdrplay_binding, monkeypatch, scenario, expected
):
    monkeypatch.setenv("TEST_SOAPY_SCENARIO", scenario)
    result = await runtime.discover_iq_sources(
        params_by_kind={"soapy": {"device_args": "driver=sdrplay"}}
    )
    availability, state, reason = expected
    assert result.providers["soapy"] == IqProviderDiscovery(
        availability, state, reason=reason
    )


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_soapy_discovery_reaps_child_on_timeout(
    registry, monkeypatch, virtual_clock, frozen
):
    calls = []

    async def communicate(_data):
        calls.append("communicate")
        await asyncio.Future()

    async def wait():
        calls.append("wait")

    async def spawn(*_args, **_kwargs):
        return SimpleNamespace(
            communicate=communicate, kill=lambda: calls.append("kill"), wait=wait
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(soapy_source.sys, "frozen", frozen, raising=False)
    registry.register_source_kind(
        "soapy", lambda spec: FakeIqSource(), discover=soapy_source.discover_soapy
    )
    pending = asyncio.create_task(registry.discover_iq_sources(timeout_s=1.0))
    await virtual_clock.elapse(1.0)
    assert (await pending).providers["soapy"].state == "timeout"
    assert calls == ["communicate", "kill", "wait"]


def test_remote_native_load_failure_is_not_a_missing_module(monkeypatch):
    module = SimpleNamespace(
        KwargsFromString=lambda args: {"driver": "remote"},
        listModules=lambda: ["/effective/libremoteSupport.so"],
        loadModule=lambda path: "dependent library not found",
        getLoaderResult=lambda path: {},
    )
    monkeypatch.setattr(soapy_source, "import_module", lambda name: module)
    result = soapy_source._inspect_soapy("driver=remote")
    assert result.availability == "native_loader_failed"


def test_discovery_choice_reports_configured_rate_ahead_of_catalog():
    from rigplane.sdr.descriptors import choose_device_paths

    path = IqDevicePath("soapy", "Device", {"sample_rate_hz": 2_400_000})
    catalog = IqKnownPath("soapy", "Device", 10, "Native driver", 2_048_000)
    [choice] = choose_device_paths([path], [catalog])
    assert choice.sample_rate_hz == choice.path["sample_rate_hz"] == 2_400_000

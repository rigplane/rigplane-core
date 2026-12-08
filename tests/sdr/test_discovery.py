"""Registry discovery and device selection without live hardware."""

from __future__ import annotations

import asyncio
import errno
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
        return IqProviderDiscovery("available", "found", (driver,))

    driver = IqDevicePath("sdr", "Named SDR", {"serial": "001"}, serial="001")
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
    registry.register_source_kind("sdr", lambda spec: FakeIqSource(), discover=probe)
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

    registry._SOURCE_KINDS.clear()
    fallback = await registry.discover_iq_sources(
        extra_paths=(audio,), known_paths=facts
    )
    [picked] = fallback.sources
    assert picked.kind == "audio"
    assert picked.capabilities.tuning == "slaved"
    assert picked.sample_rate_hz == 192_000
    assert picked.reason == "Sound-card compatibility mode"


@pytest.mark.asyncio
async def test_same_model_with_different_serials_yields_two_devices(registry):
    paths = (
        IqDevicePath("driver", "Device", {"serial": "A"}, serial="A"),
        IqDevicePath("audio", "USB Audio", {"serial": "B"}, serial="B"),
    )
    facts = (
        IqKnownPath("driver", "Device", 100, "Full-rate driver", model="demo"),
        IqKnownPath("audio", "USB Audio", 10, "Sound-card mode", model="demo"),
    )
    result = await registry.discover_iq_sources(extra_paths=paths, known_paths=facts)
    assert [source.kind for source in result.sources] == ["driver", "audio"]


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
    assert soapy_source._inspect_soapy("") == (availability, "not_probed", [])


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
    assert soapy_source._inspect_soapy("driver=test") == (availability, state, [])


def _fake_soapy(monkeypatch, registrations, enumerate_):
    def loader_result(path):
        assert path == "/effective/module"
        return registrations

    monkeypatch.setattr(
        soapy_source,
        "import_module",
        lambda name: SimpleNamespace(
            listModules=lambda: ["/effective/module"],
            loadModules=lambda: None,
            getLoaderResult=loader_result,
            Device=SimpleNamespace(enumerate=enumerate_),
            KwargsFromString=lambda args: dict(
                pair.strip().split("=", 1) for pair in args.split(",") if pair
            ),
            KwargsToString=lambda args: ",".join(
                f"{key}={value}" for key, value in args.items()
            ),
        ),
    )


def test_soapy_reports_busy_when_enumeration_exposes_it(monkeypatch):
    def busy(_args: Any):
        raise OSError(errno.EBUSY, "device in use")

    _fake_soapy(monkeypatch, {"test": ""}, busy)
    assert soapy_source._inspect_soapy("driver=test") == ("available", "busy", [])


def test_soapy_retains_names_and_device_arguments(monkeypatch):
    _fake_soapy(
        monkeypatch,
        {"test": ""},
        lambda args: [
            {"driver": "test", "serial": "001", "label": "Soapy Name, #1"},
        ],
    )
    assert soapy_source._inspect_soapy("driver=test") == (
        "available",
        "found",
        [("Soapy Name, #1", "driver=test,serial=001", None, "001")],
    )


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_soapy_discovery_reaps_child_on_timeout(
    registry, monkeypatch, virtual_clock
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
    registry.register_source_kind(
        "soapy", lambda spec: FakeIqSource(), discover=soapy_source.discover_soapy
    )
    pending = asyncio.create_task(registry.discover_iq_sources(timeout_s=1.0))
    await virtual_clock.elapse(1.0)
    assert (await pending).providers["soapy"].state == "timeout"
    assert calls == ["communicate", "kill", "wait"]

"""Contract coverage for IQ discovery metadata and optional source parts."""

from dataclasses import asdict
from pathlib import Path

import pytest

from rigplane.profiles.rig_loader import load_rig
from rigplane.sdr import FakeIqSource
from rigplane.sdr.descriptors import (
    SOAPY_DISCOVERY_RULES,
    IqDevicePath,
    IqKnownPath,
    IqParameter,
    choose_device_paths,
)
from rigplane.sdr.protocol import (
    IqFailureSource,
    IqResolvedSource,
    IqRetuneSource,
    IqSource,
    IqStartGuard,
)
from rigplane.sdr.runtime import list_iq_source_descriptors, parse_iq_source_spec
from rigplane.sdr.types import (
    IQ_FAILURE_MESSAGES,
    IqDisplayConfig,
    IqRetune,
    IqSourceError,
    SoapySourceSpec,
    UdpIqSourceSpec,
)


def test_builtin_descriptor_parameters_and_defaults():
    descriptors = {d.kind: d for d in list_iq_source_descriptors("xiegu_udp")}
    soapy = {p.name: p for p in descriptors["soapy"].parameters}
    assert soapy == {
        "device_args": IqParameter("device_args", "string", required=True),
        "sample_rate_hz": IqParameter(
            "sample_rate_hz", "integer", 2_400_000, minimum=1
        ),
        "gain_db": IqParameter("gain_db", "number", nullable=True),
        "ppm": IqParameter("ppm", "number", 0.0),
        "freq_offset_hz": IqParameter("freq_offset_hz", "integer", 0),
        "invert_spectrum": IqParameter("invert_spectrum", "boolean", False),
        "span_hz": IqParameter("span_hz", "integer", nullable=True, minimum=1),
        "extra_settings": IqParameter("extra_settings", "string_map", nullable=True),
    }
    udp = {p.name: p for p in descriptors["xiegu_udp"].parameters}
    assert udp == {
        "host": IqParameter("host", "string", required=True),
        "radio_port": IqParameter(
            "radio_port", "integer", required=True, minimum=1, maximum=65535
        ),
        "receive_port": IqParameter(
            "receive_port", "integer", required=True, minimum=0, maximum=65535
        ),
        "sample_rate_hz": IqParameter(
            "sample_rate_hz", "integer", required=True, minimum=1
        ),
        "samples_per_datagram": IqParameter(
            "samples_per_datagram",
            "integer",
            required=True,
            minimum=1,
            maximum=65507 // 4,
        ),
        "center_offset_hz": IqParameter("center_offset_hz", "integer", required=True),
        "usable_bandwidth_hz": IqParameter(
            "usable_bandwidth_hz", "integer", nullable=True, minimum=1
        ),
        "tune_min_hz": IqParameter("tune_min_hz", "integer", required=True, minimum=0),
        "tune_max_hz": IqParameter(
            "tune_max_hz", "integer", required=True, maximum=2**64 - 1
        ),
    }
    assert descriptors["xiegu_udp"].profile_protocol == "xiegu_udp"
    spec = parse_iq_source_spec("soapy", {"device_args": "driver=test"})
    assert isinstance(spec, SoapySourceSpec)
    assert spec.config.sample_rate_hz == 2_400_000
    assert spec.config.gain_db is None and spec.config.extra_settings == {}


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({}, "device_args: required"),
        ({"device_args": " "}, "device_args: expected string"),
        (
            {"device_args": "test", "sample_rate_hz": True},
            "sample_rate_hz: expected integer",
        ),
        (
            {"device_args": "test", "sample_rate_hz": 0},
            "sample_rate_hz: minimum is 1",
        ),
        ({"device_args": "test", "gain_db": float("inf")}, "gain_db: expected number"),
        (
            {"device_args": "test", "extra_settings": {"x": 1}},
            "extra_settings: expected string_map",
        ),
        ({"device_args": "test", "other": 1}, "unknown IQ parameter"),
    ],
)
def test_descriptor_parser_rejects_invalid_parameters(params, message):
    with pytest.raises(ValueError, match=message):
        parse_iq_source_spec("soapy", params)


@pytest.mark.parametrize(
    ("name", "expected_kinds"),
    [
        ("g7250", {"soapy", "xiegu_udp"}),
        ("ic705", {"soapy"}),
        ("ftx1", {"soapy"}),
    ],
)
def test_profile_iq_lan_drives_descriptor_eligibility(name, expected_kinds):
    profile = load_rig(Path(__file__).parents[2] / "rigs" / f"{name}.toml").to_profile()
    iq_lan = profile.iq_lan
    protocol = iq_lan.protocol if iq_lan else None
    assert {d.kind for d in list_iq_source_descriptors(protocol)} == expected_kinds
    if iq_lan is not None:
        params = iq_lan.wire_params()
        assert params == {
            "radio_port": 50002,
            "receive_port": 50001,
            "sample_rate_hz": 48000,
            "samples_per_datagram": 192,
            "center_offset_hz": 8000,
            "usable_bandwidth_hz": 40000,
            "tune_min_hz": 100000,
            "tune_max_hz": 54000000,
        }
        spec = parse_iq_source_spec(protocol, {"host": "192.0.2.1", **params})
        assert isinstance(spec, UdpIqSourceSpec)
        wire = asdict(spec)
        assert wire.pop("kind") == protocol
        assert parse_iq_source_spec(protocol, wire) == spec
        assert hash(UdpIqSourceSpec(**wire)) == hash(spec)


def test_discovery_rules_identify_local_and_remote_paths():
    local, remote = SOAPY_DISCOVERY_RULES
    assert local.match == {"driver": "sdrplay"}
    assert remote.match == {"driver": "remote", "remote:driver": "sdrplay"}
    assert local.identity == remote.identity == "sdrplay:rspduo"
    assert local.required == ("serial",)
    assert remote.required == ("serial", "remote")
    assert local.preference > remote.preference
    assert local.preference_key == remote.preference_key == "mode"
    assert local.preference_values == remote.preference_values == {"ST": 2}


def test_discovery_rate_prefers_typed_configured_rate():
    params = {"device_args": "driver=test", "sample_rate_hz": 48_000}
    spec = parse_iq_source_spec("soapy", params)
    assert isinstance(spec, SoapySourceSpec)
    path = IqDevicePath(
        "soapy", "Receiver", params, sample_rate_hz=spec.config.sample_rate_hz
    )
    known = IqKnownPath("soapy", "Receiver", 1, "Known", sample_rate_hz=384_000)
    (source,) = choose_device_paths((path,), (known,))
    assert source.sample_rate_hz == 48_000


def test_discovery_rate_ignores_conflicting_params():
    path = IqDevicePath(
        "soapy", "Receiver", {"sample_rate_hz": 0}, sample_rate_hz=48_000
    )
    known = IqKnownPath("soapy", "Receiver", 1, "Known", sample_rate_hz=384_000)
    (source,) = choose_device_paths((path,), (known,))
    assert source.sample_rate_hz == 48_000


def test_discovery_rate_falls_back_to_known_path():
    path = IqDevicePath("soapy", "Receiver", {"sample_rate_hz": 96_000})
    known = IqKnownPath("soapy", "Receiver", 1, "Known", sample_rate_hz=384_000)
    (source,) = choose_device_paths((path,), (known,))
    assert source.sample_rate_hz == 384_000
    (unknown,) = choose_device_paths((path,), ())
    assert unknown.sample_rate_hz is None


def test_new_value_types_and_failure_reasons():
    display = IqDisplayConfig()
    assert asdict(display) == {
        "span_hz": None,
        "freq_offset_hz": 0,
        "invert_spectrum": False,
    }
    assert IqDisplayConfig(**asdict(display)) == display
    retune = IqRetune(7_100_000, "USB")
    assert IqRetune(**asdict(retune)) == retune
    assert {retune: "event"}[IqRetune(7_100_000, "USB")] == "event"
    assert IqRetune(7_100_000).mode is None
    for reason, message in IQ_FAILURE_MESSAGES.items():
        error = IqSourceError(reason)
        assert error.reason == reason
        assert str(error) == message


def test_optional_protocols_are_structural_and_preserve_old_sources():
    class OldSource(FakeIqSource):
        failure_reason = "device_busy"

    class ExtendedSource(OldSource):
        failure_detail = "in use"
        resolved_spec = None

        def on_retune(self, callback):
            pass

        def set_start_allowed_until(self, deadline_s):
            pass

    old = OldSource()
    extended = ExtendedSource()
    assert isinstance(old, IqSource)
    assert not isinstance(old, IqFailureSource)
    assert isinstance(extended, IqSource)
    for protocol in (IqFailureSource, IqResolvedSource, IqRetuneSource, IqStartGuard):
        assert isinstance(extended, protocol)

"""Managed station IQ selection uses the shared SDR runtime."""

from __future__ import annotations

import errno
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from rigplane.cli import _build_parser
from rigplane.profiles import resolve_radio_profile
from rigplane.profiles.rig_loader import load_rig
from rigplane.scope.models import Subscription, View
from rigplane.sdr import runtime as sdr_runtime
from rigplane.sdr.fake import FakeIqSource
from rigplane.sdr.runtime import list_iq_source_descriptors, parse_iq_source_spec
from rigplane.sdr.types import IqFailureReason, IqSourceError, SoapySourceSpec
from rigplane.testing.timing import VirtualClock
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import SdrStatusPublic
from tests.web.test_sdr_scope_source import _AudioRadio, _run_cmd_web


@pytest.fixture
def selection() -> dict[str, Any]:
    params = {
        "device_args": "driver=test,serial=123",
        "sample_rate_hz": 2_400_000,
        "gain_db": 7.5,
        "invert_spectrum": True,
        "extra_settings": {"test.setting": "value"},
    }
    descriptor = next(d for d in list_iq_source_descriptors() if d.kind == "soapy")
    assert params.keys() <= {parameter.name for parameter in descriptor.parameters}
    parse_iq_source_spec(descriptor.kind, params)
    return {"kind": descriptor.kind, "params": params}


@pytest.mark.parametrize("command", ["station", "web"])
def test_pro_validate_station_args_contract(
    command: str, selection: dict[str, Any]
) -> None:
    parsed = _build_parser().parse_args([command, "--iq-source", json.dumps(selection)])
    assert parsed.iq_source == parse_iq_source_spec(
        selection["kind"], selection["params"]
    )
    assert isinstance(parsed.iq_source, SoapySourceSpec)
    assert dict(parsed.iq_source.config.extra_settings) == {"test.setting": "value"}


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        "[]",
        "null",
        "7",
        '"soapy"',
        "{}",
        '{"kind": "soapy"}',
        '{"kind": "soapy", "params": {}, "extra": true}',
        '{"kind": [], "params": {}}',
        '{"kind": "no-such-kind", "params": {}}',
        '{"kind": "soapy", "params": []}',
        '{"kind": "soapy", "params": {"device_args": 7}}',
        '{"kind": "soapy", "params": {"device_args": "test", "gain_db": true}}',
        '{"kind": "soapy", "params": {"device_args": "test", "unknown": 1}}',
    ],
)
def test_bad_iq_selection_is_a_plain_parse_error(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        _build_parser().parse_args(["station", "--iq-source", value])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "--iq-source" in error
    assert "Traceback" not in error


@pytest.mark.parametrize("command", ["station", "web"])
@pytest.mark.parametrize("json_first", [True, False])
@pytest.mark.parametrize(
    "legacy",
    [
        ["--scope-source", "auto"],
        ["--sdr-device", "driver=test"],
        ["--sdr-sample-rate", "2400000"],
        ["--sdr-gain", "auto"],
        ["--sdr-span-hz", "12000"],
        ["--sdr-ppm", "0"],
        ["--sdr-offset-hz", "0"],
        ["--sdr-invert"],
        ["--sdr-setting", "test.setting=value"],
    ],
)
def test_iq_selection_excludes_legacy_group(
    command: str,
    json_first: bool,
    legacy: list[str],
    selection: dict[str, Any],
) -> None:
    typed = ["--iq-source", json.dumps(selection)]
    flags = [*typed, *legacy] if json_first else [*legacy, *typed]
    with pytest.raises(SystemExit) as exc:
        _build_parser().parse_args([command, *flags])
    assert exc.value.code == 2


@pytest.mark.parametrize("command", ["station", "web"])
def test_legacy_sdr_flags_remain_separate(command: str) -> None:
    parsed = _build_parser().parse_args(
        [command, "--sdr-device", "driver=test", "--sdr-gain", "7.5"]
    )
    assert parsed.iq_source is None
    assert parsed.sdr_device == "driver=test"
    assert parsed.sdr_gain == "7.5"


@pytest.mark.parametrize("command", ["station", "web"])
async def test_cli_passes_typed_selection_without_legacy_environment(
    command: str, selection: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    code, config = await _run_cmd_web(
        monkeypatch,
        {
            "RIGPLANE_SCOPE_SOURCE": "hardware",
            "RIGPLANE_SDR_DEVICE": "driver=stale",
            "RIGPLANE_SDR_PPM": "invalid",
        },
        "--iq-source",
        json.dumps(selection),
        command=command,
    )
    assert code == 0
    assert isinstance(config, WebConfig)
    expected = parse_iq_source_spec(selection["kind"], selection["params"])
    assert isinstance(expected, SoapySourceSpec)
    assert config.iq_source == expected
    assert config.sdr_config == expected.config
    assert config.scope_source == "auto"


@pytest.mark.parametrize("model", ["IC-705", "IC-7300", "IC-7610"])
async def test_selection_uses_shared_controller_hub_and_status(
    model: str,
    selection: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    parsed = _build_parser().parse_args(
        ["station", "--iq-source", json.dumps(selection)]
    )
    spec = parsed.iq_source
    assert isinstance(spec, SoapySourceSpec)
    provider = FakeIqSource(
        sample_rate_hz=spec.config.sample_rate_hz, resolved_spec=spec
    )
    seen: list[SoapySourceSpec] = []

    def factory(received: SoapySourceSpec) -> FakeIqSource:
        assert received == spec
        seen.append(received)
        return provider

    monkeypatch.setitem(
        sdr_runtime._SOURCE_KINDS,
        spec.kind,
        replace(sdr_runtime._SOURCE_KINDS[spec.kind], factory=factory),
    )
    radio = _AudioRadio()
    server = WebServer(radio, WebConfig(radio_model=model, iq_source=spec))
    assert server._get_profile() == resolve_radio_profile(model=model)
    audio_source = server._audio_scope_source
    assert audio_source is not None
    hub = server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    source._start_worker = False
    assert source._invert_spectrum is spec.config.invert_spectrum
    assert seen == [spec]
    assert not provider._is_open
    subscription = await hub.subscribe(
        Subscription("iq_fft", None, View(14_024_000, 14_124_000), 689, 20)
    )
    try:
        assert provider._is_open
        assert source._controller is not None
        source.on_radio_state(14_074_000, False)
        assert provider.center_freq_hz == 14_074_000 - provider.sample_rate_hz // 4
        provider.pump(1)
        source.producer.process_pending()
        await virtual_clock.elapse(0)
        assert await subscription.receive()
        status = SdrStatusPublic.model_validate(server.build_public_state()["sdr"])
        assert status.state == "streaming"
        assert status.reasonCode is None
        assert status.device == spec.config.device_args
        assert status.sampleRateHz == spec.config.sample_rate_hz
        assert server._audio_scope_source is audio_source
        assert server._radio is radio
    finally:
        await subscription.close()
    assert not provider._is_open


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ImportError("binding absent"), "binding_missing"),
        (OSError(errno.EBUSY, "device occupied"), "device_busy"),
        (IqSourceError("module_missing"), "module_missing"),
        (IqSourceError("vendor_api_missing"), "vendor_api_missing"),
    ],
)
async def test_open_failure_retains_reason_and_other_services(
    error: Exception,
    reason: IqFailureReason,
    selection: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = parse_iq_source_spec(selection["kind"], selection["params"])

    class FailingSource(FakeIqSource):
        def open(self) -> None:
            raise error

    provider = FailingSource()

    def factory(received: SoapySourceSpec) -> FakeIqSource:
        assert received == spec
        return provider

    monkeypatch.setitem(
        sdr_runtime._SOURCE_KINDS,
        spec.kind,
        replace(sdr_runtime._SOURCE_KINDS[spec.kind], factory=factory),
    )
    radio = _AudioRadio()
    server = WebServer(radio, WebConfig(radio_model="IC-705", iq_source=spec))
    audio_source = server._audio_scope_source
    hub = server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    with pytest.raises(type(error)):
        await hub.subscribe(
            Subscription("iq_fft", None, View(14_024_000, 14_124_000), 689, 20)
        )
    status = SdrStatusPublic.model_validate(server.build_public_state()["sdr"])
    assert status.state == "error"
    assert status.reasonCode == reason
    assert status.lastError == str(error)
    assert source.failure_detail == str(error)
    assert not provider._is_open
    assert server._radio is radio
    assert server._audio_scope_source is audio_source
    assert audio_source is not None
    assert "audio_fft" in hub.source_ids()


async def test_construction_failure_does_not_abort_scope_hub(
    selection: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = parse_iq_source_spec(selection["kind"], selection["params"])
    error = IqSourceError("vendor_api_missing")

    def factory(received: SoapySourceSpec) -> FakeIqSource:
        assert received == spec
        raise error

    monkeypatch.setitem(
        sdr_runtime._SOURCE_KINDS,
        spec.kind,
        replace(sdr_runtime._SOURCE_KINDS[spec.kind], factory=factory),
    )
    radio = _AudioRadio()
    server = WebServer(radio, WebConfig(radio_model="IC-705", iq_source=spec))
    assert "audio_fft" in server.scope_hub.source_ids()
    assert server._iq_scope_source is None
    status = SdrStatusPublic.model_validate(server.build_public_state()["sdr"])
    assert status.state == "error"
    assert status.reasonCode == error.reason
    assert status.lastError == str(error)
    assert server._radio is radio


async def test_radio_lan_spec_uses_same_registration_without_soapy_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = load_rig(Path(__file__).parents[1] / "rigs" / "g7250.toml").to_profile()
    assert profile.iq_lan is not None
    selection = {
        "kind": profile.iq_lan.protocol,
        "params": {"host": "192.0.2.1", **profile.iq_lan.wire_params()},
    }
    parsed = _build_parser().parse_args(
        ["station", "--iq-source", json.dumps(selection)]
    )
    spec = parsed.iq_source
    provider = FakeIqSource(
        sample_rate_hz=profile.iq_lan.sample_rate_hz, resolved_spec=spec
    )

    def factory(received: object) -> FakeIqSource:
        assert received == spec
        return provider

    monkeypatch.setitem(
        sdr_runtime._SOURCE_KINDS,
        spec.kind,
        replace(sdr_runtime._SOURCE_KINDS[spec.kind], factory=factory),
    )
    server = WebServer(None, WebConfig(radio_model="G7250", iq_source=parsed.iq_source))
    assert "iq_fft" in server.scope_hub.source_ids()
    assert server._config.sdr_config is None
    status = SdrStatusPublic.model_validate(server.build_public_state()["sdr"])
    assert status.sampleRateHz == provider.sample_rate_hz
    assert status.device == parsed.iq_source.kind
    subscription = await server.scope_hub.subscribe(
        Subscription("iq_fft", None, View(14_024_000, 14_124_000), 689, 20)
    )
    try:
        source = server._iq_scope_source
        assert source is not None
        assert source._controller is not None
        assert provider._is_open
        assert source.resolved_spec == spec
    finally:
        await subscription.close()
    assert not provider._is_open

"""MOR-4795: AF SQL is a connect-time menu setting on the active RX route."""

from hashlib import sha256
import json
from pathlib import Path
import tomllib
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.ic705.serial import Ic705SerialRadio
from rigplane.core.exceptions import CommandRejectedError
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.types import CivFrame
from rigplane.profiles import get_radio_profile
from rigplane.runtime._state_queries import build_state_queries
from rigplane.runtime.radio import IcomRadio
from rigplane.web.server import WebConfig, WebServer

RIGS = Path(__file__).resolve().parents[1] / "rigs"


@pytest.mark.parametrize(
    "model, outputs",
    [
        ("IC-7300", {"usb": "0061"}),
        ("IC-705", {"usb": "0111", "wlan": "0115"}),
        ("IC-7610", {"acc": "0077", "usb": "0083", "lan": "0087"}),
    ],
)
def test_radio_setting_profile(model, outputs):
    profile = get_radio_profile(model)
    setting = profile.squelch_audio
    assert setting.kind == "radio_setting"
    assert set(setting.outputs) == set(outputs)
    for output, suffix in outputs.items():
        menu = setting.outputs[output]
        wire = tuple(bytes.fromhex("1a05" + suffix))
        assert profile.command_map.get(menu.get_command) == wire
        assert profile.command_map.get(menu.set_command) == wire
        assert menu.menu_path.endswith("AF SQL")
        assert all(
            (query.command, query.sub, query.data) != (*wire[:2], bytes(wire[2:]))
            for query in build_state_queries(profile)
        )


def test_software_gate_profile():
    profile = get_radio_profile("FTX-1")
    assert profile.squelch_audio.kind == "software_gate"
    assert (
        profile.state_acquisition.policy_for(
            FieldPath.receiver("main", "operator_toggles", "dcd")
        ).cadence_seconds
        == 0.075
    )
    assert get_radio_profile("FT-991A").squelch_audio is None


@pytest.mark.parametrize("initial", [b"\x00", b"\x01", b"\x02", None])
@pytest.mark.parametrize("network", [False, True], ids=["usb", "wlan"])
async def test_connect_reads_active_menu_once(monkeypatch, initial, network):
    radio = (
        IcomRadio("192.0.2.1", model="IC-705")
        if network
        else Ic705SerialRadio(device="/dev/null")
    )
    monkeypatch.setattr(type(radio), "connected", True)
    suffix = bytes.fromhex("0115" if network else "0111")
    read = AsyncMock(
        side_effect=[TimeoutError()] if initial is None else None,
        return_value=CivFrame(0xE0, 0xA4, 0x1A, 0x05, suffix + (initial or b"")),
    )
    monkeypatch.setattr(radio._civ_runtime, "read_civ_after_dispatch", read)
    write = AsyncMock()
    monkeypatch.setattr(radio, "_send_civ_expect", write)

    await radio._read_squelch_audio_on_connect()
    await radio._read_squelch_audio_on_connect()
    read.assert_awaited_once()
    assert read.call_args.args[0][4:] == b"\x1a\x05" + suffix + b"\xfd"
    state = radio.squelch_audio_status()
    assert state["outputFollowsSquelch"] is {b"\x00": False, b"\x01": True}.get(initial)
    assert state["menuPath"] == (
        f"SET > Connectors > {'WLAN' if network else 'USB'} AF/IF Output > AF SQL"
    )
    write.assert_not_awaited()


async def test_lan_connect_completion_reads_again_for_new_epoch(monkeypatch):
    radio = IcomRadio("192.0.2.1", model="IC-7610")
    monkeypatch.setattr(type(radio), "connected", True)
    monkeypatch.setattr(radio, "_fetch_initial_state", AsyncMock())
    monkeypatch.setattr(radio, "_arm_managed_tx", AsyncMock())
    monkeypatch.setattr(radio, "_scope_session_ready", AsyncMock())
    read = AsyncMock(return_value=CivFrame(0xE0, 0x98, 0x1A, 0x05, b"\x00\x87\x01"))
    monkeypatch.setattr(radio._civ_runtime, "read_civ_after_dispatch", read)

    await radio._complete_connect()
    read.assert_awaited_once()
    assert read.call_args.args[0][4:] == bytes.fromhex("1a050087fd")
    assert radio.squelch_audio_status()["outputFollowsSquelch"] is True

    radio._civ_epoch += 1
    assert radio.squelch_audio_status() is None
    await radio._complete_connect()
    assert read.await_count == 2


@pytest.mark.parametrize("confirmed", [True, False, None])
async def test_only_explicit_enable_writes_then_reads_back(monkeypatch, confirmed):
    radio = Ic705SerialRadio(device="/dev/null")
    monkeypatch.setattr(type(radio), "connected", True)
    read = AsyncMock(side_effect=[False, confirmed])
    monkeypatch.setattr(radio, "_read_squelch_audio_setting", read)
    write = AsyncMock(return_value=CivFrame(0xE0, 0xA4, 0xFB, None, b""))
    monkeypatch.setattr(radio, "_send_civ_expect", write)

    await radio._read_squelch_audio_on_connect()
    write.assert_not_awaited()
    result = await radio.enable_squelch_audio()
    write.assert_awaited_once()
    assert write.call_args.args[0][4:] == bytes.fromhex("1a05011101fd")
    assert read.await_count == 2
    assert radio.squelch_audio_status()["outputFollowsSquelch"] is confirmed
    assert result == (
        None
        if confirmed is True
        else "not_confirmed"
        if confirmed is False
        else "read_failed"
    )


async def test_rejected_write_reports_refusal_and_reads_back(monkeypatch):
    radio = Ic705SerialRadio(device="/dev/null")
    monkeypatch.setattr(type(radio), "connected", True)
    read = AsyncMock(side_effect=[False, False])
    monkeypatch.setattr(radio, "_read_squelch_audio_setting", read)
    monkeypatch.setattr(
        radio, "_send_civ_expect", AsyncMock(side_effect=CommandRejectedError("NAK"))
    )
    await radio._read_squelch_audio_on_connect()
    assert await radio.enable_squelch_audio() == "write_failed"
    assert read.await_count == 2
    assert radio.squelch_audio_status()["outputFollowsSquelch"] is False


async def test_web_squelch_state_and_enable_refusal(monkeypatch):
    radio = Ic705SerialRadio(device="/dev/null")
    monkeypatch.setattr(type(radio), "connected", True)
    read = AsyncMock(side_effect=[False, None])
    monkeypatch.setattr(radio, "_read_squelch_audio_setting", read)
    write = AsyncMock(return_value=CivFrame(0xE0, 0xA4, 0xFB, None, b""))
    monkeypatch.setattr(radio, "_send_civ_expect", write)
    server = WebServer(radio, WebConfig(radio_model="IC-705"))

    await radio._read_squelch_audio_on_connect()
    state = server.build_public_state()
    assert state["squelchAudio"]["outputFollowsSquelch"] is False
    send = AsyncMock()
    monkeypatch.setattr(server, "_send_json", send)
    body = AsyncMock(
        return_value={"providerGeneration": state["providerGeneration"] + 1}
    )
    monkeypatch.setattr(server, "_read_json_object", body)
    await server._handle_enable_squelch_audio(None, None, None)
    send.assert_awaited_once_with(
        None, 409, "Conflict", {"refusal": "stale_connection"}
    )
    write.assert_not_awaited()

    send.reset_mock()
    body.return_value = {"providerGeneration": state["providerGeneration"]}
    await server._handle_enable_squelch_audio(None, None, None)
    send.assert_awaited_once_with(None, 409, "Conflict", {"refusal": "read_failed"})
    write.assert_awaited_once()
    assert server.build_public_state()["squelchAudio"]["outputFollowsSquelch"] is None


def test_icom_acquisition_declarations_match_main():
    models = ("ic705", "ic7300", "ic7300mk2", "ic7610", "ic905", "ic9700")
    acquisition = {
        model: tomllib.loads((RIGS / f"{model}.toml").read_text())["state_acquisition"]
        for model in models
    }
    # Pin the complete acquisition declarations from main, including the
    # capabilities and cadences that determine each transport's demand.
    digest = sha256(json.dumps(acquisition, sort_keys=True).encode()).hexdigest()
    assert digest == "26cda340755a351fa5072e597a7596e94d73b7cd225bd267442035b78d6f14ca"

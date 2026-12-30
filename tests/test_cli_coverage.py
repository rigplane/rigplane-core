"""Additional coverage tests for rigplane.cli."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import json
import logging
import threading
import types
import wave
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from cli_main_harness import run_main
from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer, FakeRigctldState

from _caps import FULL_ICOM_CAPS
from rigplane.backends.config import LanBackendConfig, SerialBackendConfig
from rigplane.backends.hamlib_probe import AuditOperation, SAFE_PROBE_OPERATIONS
from rigplane.cli import (
    _apply_log_level,
    _build_parser,
    _cmd_att,
    _cmd_audio_loopback,
    _cmd_audio_rx,
    _cmd_audio_tx,
    _cmd_discover,
    _cmd_preamp,
    _cmd_scope,
    _cmd_serve,
    _cmd_tuner,
    _cmd_web,
    _emit_audio_result,
    _run,
    _validate_audio_format_args,
    main,
)
from rigplane.core.capabilities import CAP_ATTENUATOR
from rigplane.discovery import ProbeOptions, RadioDiscoveryResult
from rigplane.profiles import get_radio_profile
from rigplane.radio_protocol import (
    AdvancedControlCapable,
    AudioCapable,
    PowerControlCapable,
    ScopeCapable,
)
from rigplane.scope import ScopeFrame


class _CapableRadio(SimpleNamespace):
    async def __aenter__(self) -> "_CapableRadio":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        _ = (exc_type, exc, tb)


AudioCapable.register(_CapableRadio)
ScopeCapable.register(_CapableRadio)
AdvancedControlCapable.register(_CapableRadio)
PowerControlCapable.register(_CapableRadio)


def _run_args(**overrides: object) -> argparse.Namespace:
    base = {
        "host": "127.0.0.1",
        "control_port": 50001,
        "user": "",
        "password": "",
        "timeout": 1.0,
        "json": False,
        "stats": False,
        "command": "status",
        "model": "IC-7610",
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _make_full_capable_mock() -> _CapableRadio:
    """Return explicit test double that satisfies capability protocols.

    All attrs must be explicitly set; Python 3.12+ runtime_checkable Protocol uses
    inspect.getattr_static which bypasses MagicMock.__getattr__.
    """
    radio = _CapableRadio()
    radio.capabilities = set(FULL_ICOM_CAPS)
    # AudioCapable
    radio.audio_bus = MagicMock()
    radio.start_audio_rx_opus = AsyncMock()
    radio.stop_audio_rx_opus = AsyncMock()
    radio.push_audio_tx_opus = AsyncMock()
    radio.start_audio_rx_pcm = AsyncMock()
    radio.stop_audio_rx_pcm = AsyncMock()
    radio.start_audio_tx_pcm = AsyncMock()
    radio.push_audio_tx_pcm = AsyncMock()
    radio.stop_audio_tx_pcm = AsyncMock()
    radio.get_audio_stats = AsyncMock(return_value={})
    radio.start_audio_tx_opus = AsyncMock()
    radio.stop_audio_tx_opus = AsyncMock()
    # ScopeCapable
    radio.enable_scope = AsyncMock()
    radio.disable_scope = AsyncMock()
    radio.on_scope_data = MagicMock()
    radio.capture_scope_frame = AsyncMock()
    radio.capture_scope_frames = AsyncMock()
    radio.set_scope_during_tx = AsyncMock()
    radio.set_scope_center_type = AsyncMock()
    radio.set_scope_fixed_edge = AsyncMock()
    # AdvancedControlCapable
    radio.send_cw_text = AsyncMock()
    radio.set_attenuator = AsyncMock()
    radio.set_attenuator_level = AsyncMock()
    radio.get_attenuator_level = AsyncMock(return_value=0)
    radio.set_preamp = AsyncMock()
    radio.get_preamp = AsyncMock(return_value=0)
    radio.set_antenna_1 = AsyncMock()
    radio.set_antenna_2 = AsyncMock()
    radio.set_rx_antenna_ant1 = AsyncMock()
    radio.set_rx_antenna_ant2 = AsyncMock()
    radio.get_antenna_1 = AsyncMock(return_value=0)
    radio.get_antenna_2 = AsyncMock(return_value=0)
    radio.get_rx_antenna_ant1 = AsyncMock(return_value=0)
    radio.get_rx_antenna_ant2 = AsyncMock(return_value=0)
    radio.set_system_date = AsyncMock()
    radio.get_system_date = AsyncMock(return_value=(2026, 1, 1))
    radio.set_system_time = AsyncMock()
    radio.get_system_time = AsyncMock(return_value=(0, 0))
    radio.set_dual_watch = AsyncMock()
    radio.get_dual_watch = AsyncMock(return_value=False)
    radio.set_tuner_status = AsyncMock()
    radio.get_tuner_status = AsyncMock(return_value=False)
    radio.set_acc1_mod_level = AsyncMock()
    radio.set_usb_mod_level = AsyncMock()
    radio.set_lan_mod_level = AsyncMock()
    radio.set_compressor = AsyncMock()
    radio.set_nb = AsyncMock()
    radio.set_nr = AsyncMock()
    radio.set_ip_plus = AsyncMock()
    radio.set_digisel = AsyncMock()
    radio.set_filter = AsyncMock()
    return radio


def _mock_radio_ctx() -> tuple[MagicMock, _CapableRadio]:
    radio_cls = MagicMock()
    radio = _make_full_capable_mock()
    radio_cls.return_value = radio
    return radio_cls, radio


def _add_managed_tx_surface(radio: _CapableRadio) -> None:
    async def actuate(_token, _operation, *, is_current):
        from rigplane.runtime.managed_tx_state import ActuationResult

        return ActuationResult.ACCEPTED if is_current() else ActuationResult.REJECTED

    async def set_ptt(_on: bool) -> None:
        pass

    radio.actuate = actuate
    radio.set_ptt = set_ptt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "handler_name"),
    [
        ("status", "_cmd_status"),
        ("freq", "_cmd_freq"),
        ("mode", "_cmd_mode"),
        ("power", "_cmd_power"),
        ("meter", "_cmd_meter"),
        ("ptt", "_cmd_ptt"),
        ("cw", "_cmd_cw"),
        ("att", "_cmd_att"),
        ("preamp", "_cmd_preamp"),
        ("web", "_cmd_web"),
        ("scope", "_cmd_scope"),
        ("serve", "_cmd_serve"),
    ],
)
async def test_run_dispatches_non_audio_commands(
    command: str, handler_name: str
) -> None:
    args = _run_args(command=command)
    if command == "ptt":
        args.state = "on"
    if command == "cw":
        args.text = "CQ"
    if command in {"freq", "mode", "power", "att", "preamp"}:
        args.value = None
    if command == "web":
        args.web_host = "127.0.0.1"
        args.web_port = 8080
        args.web_static_dir = None
    if command == "scope":
        args.frames = 1
        args.width = 800
        args.capture_timeout = 1.0
        args.spectrum_only = True
        args.output = "x.png"
        args.theme = "classic"
    if command == "serve":
        args.serve_host = "127.0.0.1"
        args.serve_port = 4532
        args.read_only = False
        args.max_clients = 1
        args.cache_ttl = 0.1
        args.wsjtx_compat = False
        args.log_level = "INFO"
        args.audit_log = None
        args.rate_limit = None

    _, radio = _mock_radio_ctx()
    if command == "web":
        _add_managed_tx_surface(radio)
    with (
        patch("rigplane.cli.create_radio", return_value=radio),
        patch("rigplane.cli.check_ports_available"),
        patch(f"rigplane.cli.{handler_name}", new_callable=AsyncMock) as handler,
    ):
        handler.return_value = 7
        rc = await _run(args)

    assert rc == 7
    if command == "web":
        handler.assert_awaited_once_with(
            radio,
            args,
            managed_tx_composition=radio._managed_tx_composition,
            shutdown_backstop=ANY,
            listening_pipeline_factory=None,
        )
    else:
        handler.assert_awaited_once_with(radio, args)


@pytest.mark.asyncio
async def test_run_web_uses_serial_backend_factory_config() -> None:
    args = _run_args(
        command="web",
        backend="serial",
        model="IC-7300",
        serial_port="/dev/tty.usbmodem-IC7610",
        serial_baud=115200,
        serial_ptt_mode="civ",
        rx_device=None,
        tx_device=None,
        web_host="127.0.0.1",
        web_port=8080,
        web_static_dir=None,
        web_bridge=None,
        web_bridge_tx_device=None,
        web_bridge_rx_only=False,
        web_rigctld=False,
        dx_cluster=None,
        callsign=None,
    )
    _, radio = _mock_radio_ctx()
    _add_managed_tx_surface(radio)
    with (
        patch("rigplane.cli.create_radio", return_value=radio) as create_radio,
        patch("rigplane.cli.check_ports_available"),
        patch("rigplane.cli._cmd_web", new_callable=AsyncMock) as cmd_web,
    ):
        cmd_web.return_value = 0
        rc = await _run(args)

    assert rc == 0
    create_radio.assert_called_once_with(
        SerialBackendConfig(
            device="/dev/tty.usbmodem-IC7610",
            baudrate=115200,
            timeout=1.0,
            radio_addr=0x94,
            rx_device=None,
            tx_device=None,
            ptt_mode="civ",
            model="IC-7300",
        )
    )
    cmd_web.assert_awaited_once_with(
        radio,
        args,
        managed_tx_composition=radio._managed_tx_composition,
        shutdown_backstop=ANY,
        listening_pipeline_factory=None,
    )


@pytest.mark.asyncio
async def test_run_serve_uses_serial_backend_factory_config() -> None:
    args = _run_args(
        command="serve",
        backend="serial",
        model="IC-7300",
        serial_port="/dev/tty.usbmodem-IC7610",
        serial_baud=115200,
        serial_ptt_mode="civ",
        rx_device="IC-7610 USB Audio RX",
        tx_device="IC-7610 USB Audio TX",
        serve_host="127.0.0.1",
        serve_port=4532,
        read_only=False,
        max_clients=4,
        cache_ttl=0.1,
        wsjtx_compat=False,
        log_level="INFO",
        audit_log=None,
        rate_limit=None,
    )
    _, radio = _mock_radio_ctx()
    with (
        patch("rigplane.cli.create_radio", return_value=radio) as create_radio,
        patch("rigplane.cli.check_ports_available"),
        patch("rigplane.cli._cmd_serve", new_callable=AsyncMock) as cmd_serve,
    ):
        cmd_serve.return_value = 0
        rc = await _run(args)

    assert rc == 0
    create_radio.assert_called_once_with(
        SerialBackendConfig(
            device="/dev/tty.usbmodem-IC7610",
            baudrate=115200,
            timeout=1.0,
            radio_addr=0x94,
            rx_device="IC-7610 USB Audio RX",
            tx_device="IC-7610 USB Audio TX",
            ptt_mode="civ",
            model="IC-7300",
        )
    )
    cmd_serve.assert_awaited_once_with(radio, args)


def _lan_run_args(command: str) -> argparse.Namespace:
    args = _run_args(command=command)
    if command in {"web", "station"}:
        args.web_host = "127.0.0.1"
        args.web_port = 8080
    if command == "serve":
        args.serve_host = "127.0.0.1"
        args.serve_port = 4532
    return args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "handler_name"),
    [("web", "_cmd_web"), ("station", "_cmd_web"), ("serve", "_cmd_serve")],
)
async def test_run_resident_command_builds_lan_radio_with_auto_reconnect(
    command: str, handler_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ICOM_PASS", raising=False)
    _, radio = _mock_radio_ctx()
    if command in {"web", "station"}:
        _add_managed_tx_surface(radio)
    with (
        patch("rigplane.cli.create_radio", return_value=radio) as create_radio,
        patch("rigplane.cli.check_ports_available"),
        patch(f"rigplane.cli.{handler_name}", new_callable=AsyncMock) as handler,
    ):
        handler.return_value = 0
        rc = await _run(_lan_run_args(command))

    assert rc == 0
    assert create_radio.call_count == 1
    config = create_radio.call_args.args[0]
    assert config == LanBackendConfig(
        host="127.0.0.1",
        port=50001,
        timeout=1.0,
        radio_addr=0x98,
        auto_reconnect=True,
        model="IC-7610",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "handler_name"),
    [
        ("status", "_cmd_status"),
        ("freq", "_cmd_freq"),
        ("mode", "_cmd_mode"),
        ("meter", "_cmd_meter"),
    ],
)
async def test_run_one_shot_command_builds_lan_radio_without_auto_reconnect(
    command: str, handler_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ICOM_PASS", raising=False)
    _, radio = _mock_radio_ctx()
    with (
        patch("rigplane.cli.create_radio", return_value=radio) as create_radio,
        patch(f"rigplane.cli.{handler_name}", new_callable=AsyncMock) as handler,
    ):
        handler.return_value = 0
        rc = await _run(_lan_run_args(command))

    assert rc == 0
    assert create_radio.call_count == 1
    config = create_radio.call_args.args[0]
    assert config.auto_reconnect is False
    assert config == LanBackendConfig(
        host="127.0.0.1",
        port=50001,
        timeout=1.0,
        radio_addr=0x98,
        model="IC-7610",
    )


@pytest.mark.asyncio
async def test_run_dispatches_power_on_off_and_unknown_paths(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, radio = _mock_radio_ctx()
    radio.get_powerstat = AsyncMock(return_value=True)
    radio.set_powerstat = AsyncMock()
    radio.set_rf_power = AsyncMock()
    with patch("rigplane.cli.create_radio", return_value=radio):
        rc_on = await _run(_run_args(command="power-on"))
        rc_off = await _run(_run_args(command="power-off"))
    assert rc_on == 0
    assert rc_off == 0
    radio.set_powerstat.assert_any_await(True)
    radio.set_powerstat.assert_any_await(False)

    bad_audio = _run_args(command="audio", audio_command="invalid")
    with patch("rigplane.cli.create_radio", return_value=radio):
        rc_bad = await _run(bad_audio)
    assert rc_bad == 1
    assert "unknown audio command" in capsys.readouterr().err.lower()

    with (
        patch("rigplane.cli.create_radio", return_value=radio),
        patch("rigplane.cli._cmd_status", new_callable=AsyncMock) as status_cmd,
    ):
        status_cmd.return_value = 9
        rc_fallback = await _run(_run_args(command="something-else"))
    assert rc_fallback == 9
    status_cmd.assert_awaited()


def test_validate_audio_format_negative_values() -> None:
    assert _validate_audio_format_args(0, 1) == "--sample-rate must be > 0."
    assert _validate_audio_format_args(48000, 0) == "--channels must be > 0."


def test_emit_audio_result_text_stats(capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(json=False, stats=True)
    _emit_audio_result(args, message="done", payload={"tx_frames": 3, "bytes": 100})
    out = capsys.readouterr().out
    assert "done" in out
    assert "tx_frames: 3" in out
    assert "bytes: 100" in out


def _make_audio_capable_mock(base: MagicMock | None = None) -> MagicMock:
    """Return a mock that satisfies isinstance(..., AudioCapable) in CLI.

    All attrs must be explicitly set; Python 3.12+ runtime_checkable Protocol uses
    inspect.getattr_static which bypasses MagicMock.__getattr__.
    """
    radio = base if base is not None else AsyncMock()
    radio.capabilities = set(FULL_ICOM_CAPS)
    radio.audio_bus = MagicMock()
    radio.start_audio_rx_opus = AsyncMock()
    radio.stop_audio_rx_opus = AsyncMock()
    radio.push_audio_tx_opus = AsyncMock()
    radio.start_audio_rx_pcm = AsyncMock()
    radio.stop_audio_rx_pcm = AsyncMock()
    radio.start_audio_tx_pcm = AsyncMock()
    radio.push_audio_tx_pcm = AsyncMock()
    radio.stop_audio_tx_pcm = AsyncMock()
    radio.get_audio_stats = AsyncMock(return_value={})
    radio.start_audio_tx_opus = AsyncMock()
    radio.stop_audio_tx_opus = AsyncMock()
    return radio


async def test_cmd_audio_rx_stop_failure_and_write_failure(
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    radio = _make_audio_capable_mock(AsyncMock())

    async def start_rx(cb, **_kwargs):
        cb(b"\x01\x02" * 960)

    radio.start_audio_rx_pcm = AsyncMock(side_effect=start_rx)
    radio.stop_audio_rx_pcm = AsyncMock(side_effect=RuntimeError("stop failed"))
    args_ok = argparse.Namespace(
        output_file=str(tmp_path / "rx.wav"),
        seconds=0.001,
        sample_rate=48000,
        channels=1,
        json=False,
        stats=False,
    )
    with patch("rigplane.cli.logger.debug") as log_debug:
        rc = await _cmd_audio_rx(radio, args_ok)
    assert rc == 0
    assert "Saved RX audio" in capsys.readouterr().out
    assert log_debug.called

    args_bad = argparse.Namespace(
        output_file=str(tmp_path / "bad.wav"),
        seconds=0.001,
        sample_rate=48000,
        channels=1,
        json=False,
        stats=False,
    )
    with patch("rigplane.cli.wave.open", side_effect=OSError("nope")):
        rc_bad = await _cmd_audio_rx(radio, args_bad)
    assert rc_bad == 1
    assert "failed to write wav file" in capsys.readouterr().err.lower()


@pytest.mark.asyncio
async def test_cmd_audio_tx_error_branches_and_padding(
    capsys: pytest.CaptureFixture[str],
) -> None:
    radio = _make_audio_capable_mock(AsyncMock())
    radio.start_audio_tx_pcm = AsyncMock()
    radio.stop_audio_tx_pcm = AsyncMock()
    radio.push_audio_tx_pcm = AsyncMock()

    bad_fmt = argparse.Namespace(
        input_file="x.wav",
        sample_rate=0,
        channels=1,
        json=False,
        stats=False,
    )
    assert await _cmd_audio_tx(radio, bad_fmt) == 1

    args = argparse.Namespace(
        input_file="x.wav",
        sample_rate=48000,
        channels=1,
        json=False,
        stats=False,
    )
    with patch("rigplane.cli._load_wav_pcm", side_effect=wave.Error("bad wav")):
        assert await _cmd_audio_tx(radio, args) == 1
    with patch("rigplane.cli._load_wav_pcm", side_effect=RuntimeError("boom")):
        assert await _cmd_audio_tx(radio, args) == 1
    with patch("rigplane.cli._load_wav_pcm", return_value=(48000, 1, 1, b"\x00")):
        assert await _cmd_audio_tx(radio, args) == 1
    with patch("rigplane.cli._load_wav_pcm", return_value=(48000, 1, 2, b"")):
        assert await _cmd_audio_tx(radio, args) == 1

    short_pcm = b"\x01\x02" * 100
    with (
        patch("rigplane.cli._load_wav_pcm", return_value=(48000, 1, 2, short_pcm)),
        patch("rigplane.cli.asyncio.sleep", new=AsyncMock()),
    ):
        rc_ok = await _cmd_audio_tx(radio, args)
    assert rc_ok == 0
    sent_frame = radio.push_audio_tx_pcm.await_args.args[0]
    assert len(sent_frame) == 1920  # padded to one full 20ms frame

    radio.stop_audio_tx_pcm = AsyncMock(side_effect=RuntimeError("stop"))
    with (
        patch("rigplane.cli._load_wav_pcm", return_value=(48000, 1, 2, short_pcm)),
        patch("rigplane.cli.asyncio.sleep", new=AsyncMock()),
        patch("rigplane.cli.logger.debug") as log_debug,
    ):
        rc_stop_err = await _cmd_audio_tx(radio, args)
    assert rc_stop_err == 0
    assert log_debug.called
    assert "transmitted wav audio" in capsys.readouterr().out.lower()


@pytest.mark.asyncio
async def test_cmd_audio_loopback_queue_full_and_worker_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    radio = _make_audio_capable_mock(AsyncMock())
    frame = b"\x01\x02" * 960

    async def start_rx(cb, **_kwargs):
        for _ in range(600):
            cb(frame)

    radio.start_audio_rx_pcm = AsyncMock(side_effect=start_rx)
    radio.stop_audio_rx_pcm = AsyncMock()
    radio.start_audio_tx_pcm = AsyncMock()
    radio.stop_audio_tx_pcm = AsyncMock()
    radio.push_audio_tx_pcm = AsyncMock()
    args = argparse.Namespace(
        seconds=0.01,
        sample_rate=48000,
        channels=1,
        json=True,
        stats=False,
    )
    # Patch asyncio.sleep to skip tx_worker frame-interval delays (0.02s × N frames)
    _real_sleep = asyncio.sleep

    async def _no_frame_sleep(delay, *a, **kw):
        if delay <= 0.02:
            return
        return await _real_sleep(delay, *a, **kw)

    with patch("asyncio.sleep", _no_frame_sleep):
        rc = await _cmd_audio_loopback(radio, args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dropped_frames"] > 0

    args_bad = argparse.Namespace(
        seconds=0.0,
        sample_rate=48000,
        channels=1,
        json=False,
        stats=False,
    )
    assert await _cmd_audio_loopback(radio, args_bad) == 1

    async def start_rx_one(cb, **_kwargs):
        cb(frame)

    radio.start_audio_rx_pcm = AsyncMock(side_effect=start_rx_one)
    radio.push_audio_tx_pcm = AsyncMock(side_effect=RuntimeError("tx failed"))
    radio.stop_audio_rx_pcm = AsyncMock(side_effect=RuntimeError("rx stop failed"))
    radio.stop_audio_tx_pcm = AsyncMock(side_effect=RuntimeError("tx stop failed"))
    with patch("rigplane.cli.logger.debug") as log_debug:
        with pytest.raises(RuntimeError, match="tx failed"):
            await _cmd_audio_loopback(radio, args)
    assert log_debug.call_count >= 2


@pytest.mark.asyncio
async def test_cmd_att_and_preamp_all_paths(capsys: pytest.CaptureFixture[str]) -> None:
    radio = AsyncMock()
    radio.profile = get_radio_profile("ic7300")
    radio.get_attenuator_level = AsyncMock(return_value=0)
    radio.get_preamp = AsyncMock(return_value=2)

    assert await _cmd_att(radio, argparse.Namespace(value="on", json=False)) == 0
    assert await _cmd_att(radio, argparse.Namespace(value="off", json=False)) == 0
    assert await _cmd_att(radio, argparse.Namespace(value="12", json=False)) == 0
    assert await _cmd_att(radio, argparse.Namespace(value=None, json=False)) == 0

    radio.get_attenuator_level = AsyncMock(return_value=6)
    assert await _cmd_att(radio, argparse.Namespace(value=None, json=True)) == 0

    assert await _cmd_preamp(radio, argparse.Namespace(value="off", json=False)) == 0
    assert await _cmd_preamp(radio, argparse.Namespace(value="1", json=False)) == 0
    assert await _cmd_preamp(radio, argparse.Namespace(value=None, json=False)) == 0
    assert await _cmd_preamp(radio, argparse.Namespace(value=None, json=True)) == 0
    output = capsys.readouterr().out
    assert "Attenuator" in output
    assert "Preamp" in output


@pytest.mark.asyncio
@pytest.mark.parametrize("key,db", [("IC-7300", 20), ("IC-705", 20)])
async def test_cmd_att_on_uses_profile_single_step(
    key: str, db: int, capsys: pytest.CaptureFixture[str]
) -> None:
    """MOR-2100: ``att on`` resolves to the profile's single non-zero step."""
    radio = AsyncMock()
    radio.profile = get_radio_profile(key)
    assert await _cmd_att(radio, argparse.Namespace(value="on", json=False)) == 0
    radio.set_attenuator_level.assert_awaited_once_with(db)
    radio.set_attenuator.assert_not_awaited()
    assert capsys.readouterr().out == f"Attenuator: ON ({db} dB)\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["FTX-1", "TX-500", "X6100", "X6200"])
async def test_cmd_att_on_selector_profile_omits_db(
    key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """MOR-2100: ``att on`` on a selector profile prints no dB number."""
    radio = AsyncMock()
    radio.profile = get_radio_profile(key)
    assert await _cmd_att(radio, argparse.Namespace(value="on", json=False)) == 0
    radio.set_attenuator_level.assert_awaited_once_with(1)
    radio.set_attenuator.assert_not_awaited()
    assert capsys.readouterr().out == "Attenuator: ON\n"


@pytest.mark.asyncio
async def test_cmd_att_on_stepped_profile_is_ambiguous(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """MOR-2100: ``att on`` on the IC-7610 refuses without calling a setter."""
    radio = AsyncMock()
    radio.profile = get_radio_profile("IC-7610")
    assert await _cmd_att(radio, argparse.Namespace(value="on", json=False)) == 1
    radio.set_attenuator_level.assert_not_awaited()
    radio.set_attenuator.assert_not_awaited()
    err = capsys.readouterr().err
    assert "Error:" in err
    assert "ambiguous" in err
    assert "18" in err
    assert "45" in err
    assert "rigplane att" in err


@pytest.mark.asyncio
async def test_cmd_att_on_without_profile_omits_db(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """MOR-2100: with no profile ``att on`` delegates and prints no number."""
    radio = AsyncMock()
    del radio.profile
    assert await _cmd_att(radio, argparse.Namespace(value="on", json=False)) == 0
    radio.set_attenuator.assert_awaited_once_with(True)
    radio.set_attenuator_level.assert_not_awaited()
    assert capsys.readouterr().out == "Attenuator: ON\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,expected_hint",
    [
        ("IC-7300", "0, 20"),
        ("FTX-1", "Use 'on' or 'off'."),
        ("X6100", "Use 'on' or 'off'."),
        ("X6200", "Use 'on' or 'off'."),
    ],
)
async def test_cmd_att_invalid_hint_lists_profile_values(
    key: str, expected_hint: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """MOR-2100: the invalid-value hint lists the profile's declared steps."""
    radio = AsyncMock()
    radio.profile = get_radio_profile(key)
    assert await _cmd_att(radio, argparse.Namespace(value="bogus", json=False)) == 1
    err = capsys.readouterr().err
    assert expected_hint in err
    assert "(e.g. 0, 6, 12, 18)" not in err
    radio.set_attenuator_level.assert_not_awaited()


@pytest.mark.asyncio
async def test_cmd_att_invalid_hint_without_profile(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """MOR-2100: with no profile the hint names no hardcoded dB examples."""
    radio = AsyncMock()
    del radio.profile
    assert await _cmd_att(radio, argparse.Namespace(value="bogus", json=False)) == 1
    err = capsys.readouterr().err
    assert "Use 'on', 'off', or a dB value" in err
    assert "(e.g. 0, 6, 12, 18)" not in err


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,keep_cap,rc,expected_out,expected_err,expected_db",
    [
        ("IC-7300", True, 0, "Attenuator: ON (20 dB)\n", None, 20),
        ("IC-705", True, 0, "Attenuator: ON (20 dB)\n", None, 20),
        ("FTX-1", True, 0, "Attenuator: ON\n", None, 1),
        ("X6100", True, 0, "Attenuator: ON\n", None, 1),
        ("X6200", True, 0, "Attenuator: ON\n", None, 1),
        (
            "IC-7610",
            True,
            1,
            "",
            "declared values: 0, 3, 6, 9, 12, 15, 18, 21, "
            "24, 27, 30, 33, 36, 39, 42, 45",
            None,
        ),
        (
            "IC-7300",
            False,
            1,
            "",
            "does not support attenuator control",
            None,
        ),
    ],
)
async def test_run_att_dispatch_uses_profile(
    key: str,
    keep_cap: bool,
    rc: int,
    expected_out: str,
    expected_err: str | None,
    expected_db: int | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """MOR-2100 round 2: ``att on`` through the real ``_run`` dispatch."""
    _, radio = _mock_radio_ctx()
    radio.profile = get_radio_profile(key)
    if keep_cap:
        assert CAP_ATTENUATOR in radio.capabilities
    else:
        radio.capabilities.discard(CAP_ATTENUATOR)
    args = _run_args(command="att")
    args.value = "on"
    args.json = False
    with (
        patch("rigplane.cli.create_radio", return_value=radio),
        patch("rigplane.cli.check_ports_available"),
    ):
        actual_rc = await _run(args)
    assert actual_rc == rc
    captured = capsys.readouterr()
    assert captured.out == expected_out
    if expected_db is not None:
        radio.set_attenuator_level.assert_awaited_once_with(expected_db)
    else:
        radio.set_attenuator_level.assert_not_awaited()
        radio.set_attenuator.assert_not_awaited()
    if expected_err is None:
        assert captured.err == ""
    else:
        assert "Error:" in captured.err
        assert expected_err in captured.err


@pytest.mark.asyncio
@pytest.mark.parametrize("level,name", [(1, "INT"), (2, "EXT"), (3, "INT+EXT")])
@pytest.mark.parametrize("setting", [False, True])
@pytest.mark.parametrize("as_json", [False, True])
async def test_cmd_preamp_ic9700_combined_level(
    level: int,
    name: str,
    setting: bool,
    as_json: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    radio = MagicMock(spec=AdvancedControlCapable)
    radio.profile = get_radio_profile("ic9700")
    radio.get_preamp.return_value = level
    value = str(level) if setting else None

    assert await _cmd_preamp(radio, argparse.Namespace(value=value, json=as_json)) == 0

    output = capsys.readouterr().out
    if value is not None:
        radio.set_preamp.assert_awaited_once_with(level)
        assert output == f"Preamp: {name}\n"
    elif as_json:
        assert json.loads(output) == {"preamp_level": level, "preamp_name": name}
    else:
        assert output == f"Preamp: {name}\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("level,name", [(0, "OFF"), (1, "PRE1"), (2, "PRE2")])
async def test_cmd_preamp_legacy_profile_names(
    level: int, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    radio = MagicMock(spec=AdvancedControlCapable)
    radio.profile = replace(
        get_radio_profile("ic7300"), pre_values=(0, 1, 2), pre_labels=None
    )
    radio.get_preamp.return_value = level

    assert (
        await _cmd_preamp(radio, argparse.Namespace(value=str(level), json=False)) == 0
    )
    radio.set_preamp.assert_awaited_once_with(level)
    assert capsys.readouterr().out == f"Preamp: {name}\n"
    assert await _cmd_preamp(radio, argparse.Namespace(value=None, json=True)) == 0
    assert json.loads(capsys.readouterr().out) == {
        "preamp_level": level,
        "preamp_name": name,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["3", "invalid"])
async def test_cmd_preamp_legacy_profile_rejects_undeclared_values(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    radio = MagicMock(spec=AdvancedControlCapable)
    radio.profile = replace(
        get_radio_profile("ic7300"), pre_values=(0, 1, 2), pre_labels=None
    )

    assert await _cmd_preamp(radio, argparse.Namespace(value=value, json=False)) == 1
    radio.set_preamp.assert_not_awaited()
    assert "0, 1, 2" in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("labels,name", [({"3": "CUSTOM"}, "CUSTOM"), (None, "3")])
@pytest.mark.parametrize("values,rejected", [((0, 3), "1"), ((3,), "off")])
async def test_cmd_preamp_uses_declared_domain_and_name_fallback(
    labels: dict[str, str] | None,
    name: str,
    values: tuple[int, ...],
    rejected: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    radio = MagicMock(spec=AdvancedControlCapable)
    radio.profile = replace(
        get_radio_profile("ic7300"), pre_values=values, pre_labels=labels
    )
    radio.get_preamp.return_value = 3

    assert await _cmd_preamp(radio, argparse.Namespace(value="3", json=False)) == 0
    radio.set_preamp.assert_awaited_once_with(3)
    assert capsys.readouterr().out == f"Preamp: {name}\n"
    assert await _cmd_preamp(radio, argparse.Namespace(value=None, json=False)) == 0
    assert capsys.readouterr().out == f"Preamp: {name}\n"
    assert await _cmd_preamp(radio, argparse.Namespace(value=None, json=True)) == 0
    assert json.loads(capsys.readouterr().out)["preamp_name"] == name
    radio.set_preamp.reset_mock()
    assert await _cmd_preamp(radio, argparse.Namespace(value=rejected, json=False)) == 1
    radio.set_preamp.assert_not_awaited()
    assert ", ".join(str(value) for value in values) in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("value,level", [("off", 0), ("0", 0), ("1", 1), ("2", 2)])
async def test_cmd_preamp_empty_profile_domain_uses_legacy_levels(
    value: str, level: int
) -> None:
    radio = MagicMock(spec=AdvancedControlCapable)
    radio.profile = replace(get_radio_profile("ic7300"), pre_values=())

    assert await _cmd_preamp(radio, argparse.Namespace(value=value, json=False)) == 0
    radio.set_preamp.assert_awaited_once_with(level)


@pytest.mark.asyncio
async def test_main_preamp_external_rigctld_wire_and_invalid_values(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fake_rigctld import FakeRigctldServer

    monkeypatch.setenv("ICOM_DEBUG", "0")
    monkeypatch.setenv("ICOM_LOG_FILE", "off")

    def exit_as_exception(code: int) -> None:
        raise SystemExit(code)

    def invoke_main(argv: list[str]) -> int:
        with (
            patch("sys.argv", argv),
            patch("rigplane.cli.signal.signal", autospec=True),
            patch("rigplane.cli.logging.basicConfig", autospec=True),
            patch(
                "rigplane.cli.os._exit", autospec=True, side_effect=exit_as_exception
            ),
        ):
            try:
                main()
            except SystemExit as exc:
                return int(exc.code)
        raise AssertionError("main() did not exit")

    async with FakeRigctldServer() as server:
        base = [
            "rigplane",
            "--backend",
            "rigctld",
            "--host",
            server.host,
            "--port",
            str(server.port),
            "preamp",
        ]
        for value, db in [("off", 0), ("1", 10), ("2", 20)]:
            assert await asyncio.to_thread(invoke_main, [*base, value]) == 0
            assert server.commands_seen[-1] == f"L PREAMP {db}"
            assert server.state.preamp_db == db
            capsys.readouterr()

        before = [cmd for cmd in server.commands_seen if cmd.startswith("L PREAMP ")]
        for value, error in [
            ("7", "Error: preamp level must be 0, 1, or 2 (got 7)."),
            ("abc", "Error: invalid preamp value 'abc'. Use 'off', 0, 1, or 2."),
        ]:
            assert await asyncio.to_thread(invoke_main, [*base, value]) == 1
            assert capsys.readouterr().err.strip().splitlines()[-1] == error
            assert [
                cmd for cmd in server.commands_seen if cmd.startswith("L PREAMP ")
            ] == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command,expected",
    [
        (
            "status",
            {
                "frequency_hz": 14_074_000,
                "frequency_mhz": 14.074,
                "mode": "USB",
                "s_meter": -40,
                "power": "n/a",
            },
        ),
        ("meter", {"s_meter": -40, "power": "n/a", "swr": 1.2}),
        ("power", None),
    ],
)
async def test_cli_external_rigctld_unsupported_power_setting(
    command: str,
    expected: dict[str, int | float | str] | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with FakeRigctldServer() as server:
        args = _build_parser().parse_args(
            [
                "--backend=rigctld",
                f"--host={server.host}",
                f"--control-port={server.port}",
                command,
                "--json",
            ]
        )
        rc = await _run(args)
        assert not any(
            line.split()[:2] in (["l", "RFPOWER"], [r"\get_level", "RFPOWER"])
            for line in server.commands_seen
        )

    output = capsys.readouterr()
    if expected is None:
        assert rc == 1
        assert output.out == ""
        assert output.err == "Error: this radio does not support reading power level.\n"
    else:
        assert rc == 0
        assert output.err == ""
        assert json.loads(output.out) == expected


def _make_scope_capable_mock(base: MagicMock | None = None) -> MagicMock:
    """Return a mock that satisfies isinstance(..., ScopeCapable) in CLI.

    All attrs must be explicitly set; Python 3.12+ runtime_checkable Protocol uses
    inspect.getattr_static which bypasses MagicMock.__getattr__.
    """
    radio = base if base is not None else AsyncMock()
    radio.capabilities = set(FULL_ICOM_CAPS)
    radio.enable_scope = AsyncMock()
    radio.disable_scope = AsyncMock()
    radio.on_scope_data = MagicMock()
    radio.capture_scope_frame = AsyncMock()
    radio.capture_scope_frames = AsyncMock()
    radio.set_scope_during_tx = AsyncMock()
    radio.set_scope_center_type = AsyncMock()
    radio.set_scope_fixed_edge = AsyncMock()
    return radio


async def test_cmd_scope_json_image_and_error_paths(
    monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    radio = _make_scope_capable_mock(AsyncMock())
    frame = ScopeFrame(0, 1, 14_000_000, 14_350_000, b"\x01\x02", False)
    radio.capture_scope_frame = AsyncMock(return_value=frame)
    radio.capture_scope_frames = AsyncMock(return_value=[frame, frame])
    radio.disable_scope = AsyncMock()

    json_spectrum = argparse.Namespace(
        frames=1,
        width=800,
        capture_timeout=None,
        json=True,
        spectrum_only=True,
        output="scope.png",
        theme="classic",
    )
    assert await _cmd_scope(radio, json_spectrum) == 0
    assert "start_freq_hz" in capsys.readouterr().out

    mod = types.ModuleType("rigplane.scope_render")
    img = MagicMock()
    mod.render_spectrum = MagicMock(return_value=img)
    mod.render_scope_image = MagicMock()
    monkeypatch.setitem(__import__("sys").modules, "rigplane.scope_render", mod)
    image_spectrum = argparse.Namespace(
        frames=1,
        width=800,
        capture_timeout=0.5,
        json=False,
        spectrum_only=True,
        output="out.png",
        theme="classic",
    )
    assert await _cmd_scope(radio, image_spectrum) == 0
    img.save.assert_called_once_with("out.png", "PNG")

    json_waterfall = argparse.Namespace(
        frames=2,
        width=800,
        capture_timeout=0.5,
        json=True,
        spectrum_only=False,
        output="out.png",
        theme="classic",
    )
    assert await _cmd_scope(radio, json_waterfall) == 0
    waterfall_out = capsys.readouterr().out.strip().splitlines()[-1]
    assert waterfall_out.startswith("[")

    image_waterfall = argparse.Namespace(
        frames=2,
        width=800,
        capture_timeout=0.5,
        json=False,
        spectrum_only=False,
        output="wf.png",
        theme="grayscale",
    )
    assert await _cmd_scope(radio, image_waterfall) == 0
    mod.render_scope_image.assert_called_once()

    bad = argparse.Namespace(
        frames=1,
        width=800,
        capture_timeout=0.5,
        json=True,
        spectrum_only=True,
        output="x.png",
        theme="classic",
    )
    radio.capture_scope_frame = AsyncMock(side_effect=RuntimeError("capture failed"))
    radio.disable_scope = AsyncMock(side_effect=RuntimeError("disable failed"))
    with patch("rigplane.cli.logger.debug") as log_debug:
        assert await _cmd_scope(radio, bad) == 1
    assert log_debug.called


@pytest.mark.asyncio
async def test_cmd_scope_validation_and_import_error(
    monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    radio = _make_scope_capable_mock(AsyncMock())
    radio.disable_scope = AsyncMock()

    assert (
        await _cmd_scope(
            radio,
            argparse.Namespace(
                frames=0,
                width=800,
                capture_timeout=None,
                json=True,
                spectrum_only=True,
                output="x.png",
                theme="classic",
            ),
        )
        == 1
    )
    assert (
        await _cmd_scope(
            radio,
            argparse.Namespace(
                frames=1,
                width=10,
                capture_timeout=None,
                json=True,
                spectrum_only=True,
                output="x.png",
                theme="classic",
            ),
        )
        == 1
    )
    assert (
        await _cmd_scope(
            radio,
            argparse.Namespace(
                frames=1,
                width=800,
                capture_timeout=0,
                json=True,
                spectrum_only=True,
                output="x.png",
                theme="classic",
            ),
        )
        == 1
    )

    real_import = __import__

    def bad_import(name, *args, **kwargs):
        if name.endswith("scope_render"):
            raise ImportError("missing pillow")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", bad_import)
    rc = await _cmd_scope(
        radio,
        argparse.Namespace(
            frames=1,
            width=800,
            capture_timeout=0.5,
            json=False,
            spectrum_only=True,
            output="x.png",
            theme="classic",
        ),
    )
    assert rc == 1
    assert "missing pillow" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_cmd_serve_and_cmd_web_paths(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    radio = AsyncMock()

    class FakeRigctldServer:
        def __init__(self, _radio, _cfg):
            self.radio = _radio
            self.cfg = _cfg

        async def serve_forever(self):
            raise asyncio.CancelledError

    audit_logger = MagicMock()
    icom_logger = MagicMock()
    with (
        patch("rigplane.rigctld.server.RigctldServer", FakeRigctldServer),
        patch("logging.FileHandler", return_value=MagicMock()),
        patch("logging.getLogger", side_effect=[icom_logger, audit_logger]),
    ):
        args = argparse.Namespace(
            serve_host="127.0.0.1",
            serve_port=5555,
            read_only=True,
            max_clients=5,
            cache_ttl=0.2,
            wsjtx_compat=True,
            log_level="DEBUG",
            audit_log=str(tmp_path / "audit.jsonl"),
            rate_limit=10.0,
        )
        assert await _cmd_serve(radio, args) == 0
    assert audit_logger.addHandler.called
    assert "127.0.0.1:5555" in capsys.readouterr().out

    class FakeWebServer:
        def __init__(self, _radio, cfg):
            self.radio = _radio
            self.cfg = cfg

        async def serve_forever(self, *, on_started=None):
            on_started()
            raise asyncio.CancelledError

    with patch("rigplane.web.server.WebServer", FakeWebServer):
        args = argparse.Namespace(
            web_host="127.0.0.1", web_port=9090, web_static_dir=None
        )
        assert await _cmd_web(radio, args) == 0
        args2 = argparse.Namespace(
            web_host="127.0.0.1",
            web_port=9091,
            web_static_dir=str(tmp_path),
        )
        assert await _cmd_web(radio, args2) == 0


def _web_cmd_args(*, web_bridge: str | None) -> argparse.Namespace:
    """Build a minimal Namespace for _cmd_web with bridge-related fields."""
    return argparse.Namespace(
        web_host="127.0.0.1",
        web_port=9092,
        web_static_dir=None,
        web_bridge=web_bridge,
        web_bridge_tx_device=None,
        web_bridge_rx_only=False,
        web_bridge_input_gain_db=0.0,
        web_bridge_output_gain_db=0.0,
        web_bridge_label=None,
        web_bridge_max_retries=1,
        web_bridge_retry_delay=0.1,
        web_rigctld=False,
        dx_cluster=None,
        callsign=None,
    )


def test_web_managed_parser_defaults_without_auth() -> None:
    parser = _build_parser()

    args = parser.parse_args(["web", "--managed"])

    assert args.command == "web"
    assert args.managed_runtime is True
    assert args.web_host == "127.0.0.1"
    assert args.web_rigctld is True
    assert args.auth_token is None
    assert args.auth_token_file is None


def test_web_log_level_option() -> None:
    parser = _build_parser()

    assert parser.parse_args(["web"]).log_level is None
    assert parser.parse_args(["web", "--log-level", "DEBUG"]).log_level == "DEBUG"


def test_web_log_level_invalid_rejected() -> None:
    parser = _build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["web", "--log-level", "VERBOSE"])


@pytest.mark.asyncio
async def test_cmd_web_applies_log_level_to_rigplane_logger() -> None:
    radio = AsyncMock()

    class FakeWebServer:
        def __init__(self, _radio, cfg):
            self.radio = _radio
            self.cfg = cfg

        async def serve_forever(self, *, on_started=None):
            on_started()
            raise asyncio.CancelledError

    seen: dict[str, int] = {}

    def _fake_get_logger(name: str = "") -> MagicMock:
        logger_mock = MagicMock()
        logger_mock.setLevel.side_effect = lambda level: seen.__setitem__(name, level)
        return logger_mock

    with (
        patch("rigplane.web.server.WebServer", FakeWebServer),
        patch("logging.getLogger", side_effect=_fake_get_logger),
    ):
        args = argparse.Namespace(
            web_host="127.0.0.1",
            web_port=9090,
            web_static_dir=None,
            log_level="DEBUG",
        )
        assert await _cmd_web(radio, args) == 0

    assert seen.get("rigplane") == logging.DEBUG


def test_apply_log_level_noops_without_flag() -> None:
    """Without --log-level the helper must not touch any logger (#1905).

    An unconditional setLevel(INFO) would override the root DEBUG level
    installed for ICOM_DEBUG=1, so a missing (station) or None (web
    default) value must leave the logger hierarchy alone.
    """
    with patch("logging.getLogger") as get_logger:
        _apply_log_level(argparse.Namespace())
        _apply_log_level(argparse.Namespace(log_level=None))
    get_logger.assert_not_called()


@pytest.mark.asyncio
async def test_cmd_web_without_log_level_keeps_logger_untouched() -> None:
    """_cmd_web with a Namespace lacking log_level must not call setLevel (#1905)."""
    radio = AsyncMock()

    class FakeWebServer:
        def __init__(self, _radio, cfg):
            self.radio = _radio
            self.cfg = cfg

        async def serve_forever(self, *, on_started=None):
            on_started()
            raise asyncio.CancelledError

    seen: dict[str, int] = {}

    def _fake_get_logger(name: str = "") -> MagicMock:
        logger_mock = MagicMock()
        logger_mock.setLevel.side_effect = lambda level: seen.__setitem__(name, level)
        return logger_mock

    with (
        patch("rigplane.web.server.WebServer", FakeWebServer),
        patch("logging.getLogger", side_effect=_fake_get_logger),
    ):
        args = argparse.Namespace(
            web_host="127.0.0.1",
            web_port=9090,
            web_static_dir=None,
        )
        assert await _cmd_web(radio, args) == 0

    assert "rigplane" not in seen


def test_station_parser_is_managed_web_runtime() -> None:
    parser = _build_parser()

    args = parser.parse_args(["station", "--port", "0"])

    assert args.command == "station"
    assert args.managed_runtime is True
    assert args.web_host == "127.0.0.1"
    assert args.web_port == 0
    assert args.web_rigctld is True


@pytest.mark.parametrize("command", [["web"], ["web", "--managed"], ["station"]])
@pytest.mark.parametrize("option", ["--auth-token", "--auth-token-file"])
@pytest.mark.parametrize("value", ["synthetic-private-value", ""])
@pytest.mark.parametrize("joined", [False, True])
def test_retired_auth_options_reject_before_runtime_without_disclosure(
    command,
    option,
    value,
    joined,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("ICOM_LOG_FILE", "off")
    option_args = [f"{option}={value}"] if joined else [option, value]
    monkeypatch.setattr("sys.argv", ["rigplane", *command, *option_args])
    with (
        patch("rigplane.cli._run", return_value=0) as run,
        patch("rigplane.cli.os._exit", side_effect=AssertionError("runtime reached")),
        patch("rigplane.cli.logging.basicConfig"),
        patch("rigplane.cli.signal.signal"),
        patch("rigplane.cli.create_radio") as create,
        patch("pathlib.Path.read_text") as read,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    run.assert_not_called()
    create.assert_not_called()
    read.assert_not_called()
    output = capsys.readouterr()
    assert (
        "Application authentication was removed; remove --auth-token and --auth-token-file."
        in output.err
    )
    assert "synthetic-private-value" not in output.err + output.out


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [["web"], ["web", "--managed"], ["station"]])
@pytest.mark.parametrize("environment", [None, "synthetic-ignored-env"])
async def test_web_launch_without_application_auth(command, environment, monkeypatch):
    if environment is None:
        monkeypatch.delenv("RIGPLANE_AUTH_TOKEN", raising=False)
    else:
        monkeypatch.setenv("RIGPLANE_AUTH_TOKEN", environment)
    args = _build_parser().parse_args(command)
    args.web_rigctld = False
    captured = {}

    class FakeWebServer:
        def __init__(self, radio, cfg):
            captured["config"] = cfg
            self._runtime_log_path = None

        async def serve_forever(self, *, on_started=None):
            on_started()
            raise asyncio.CancelledError

    with patch("rigplane.web.server.WebServer", FakeWebServer):
        assert await _cmd_web(AsyncMock(), args) == 0
    cfg = captured["config"]
    managed = command != ["web"]
    assert cfg.auth_token == ""
    assert cfg.host == ("127.0.0.1" if managed else "0.0.0.0")
    assert cfg.emit_startup_event is managed
    # Both CLI routes that serve the web UI ("web" and "station") arm the
    # startup state gate; WebConfig defaults it off for embedders and tests.
    assert cfg.await_initial_state is True


@pytest.mark.asyncio
@pytest.mark.parametrize("radio_model", [None, "", "IC-7300"])
async def test_cmd_web_radio_model_never_falls_back_to_a_guessed_rig(radio_model):
    """R59/MOR-2425: a radio that cannot name itself leaves WebConfig's own
    ``_RADIO_MODEL_UNSPECIFIED`` sentinel in place instead of being labelled
    IC-7610."""
    from rigplane.web.server import _RADIO_MODEL_UNSPECIFIED

    args = _build_parser().parse_args(["web"])
    args.web_rigctld = False
    radio = AsyncMock()
    if radio_model is None:
        del radio.model
    else:
        radio.model = radio_model
    captured: dict[str, object] = {}

    class FakeWebServer:
        def __init__(self, _radio, cfg):
            captured["cfg"] = cfg
            self._runtime_log_path = None

        async def serve_forever(self, *, on_started=None):
            on_started()
            raise asyncio.CancelledError

    with patch("rigplane.web.server.WebServer", FakeWebServer):
        assert await _cmd_web(radio, args) == 0
    expected = radio_model or _RADIO_MODEL_UNSPECIFIED
    assert captured["cfg"].radio_model == expected


@pytest.mark.asyncio
async def test_cmd_web_managed_ignores_env_auth_and_keeps_loopback_rigctld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio = AsyncMock()
    captured: dict[str, object] = {}
    monkeypatch.setenv("RIGPLANE_AUTH_TOKEN", "env-token")

    class FakeWebServer:
        def __init__(self, _radio, cfg):
            captured["cfg"] = cfg
            self._runtime_log_path = None

        async def serve_forever(self, *, on_started=None):
            on_started()
            captured["runtime_log_path"] = self._runtime_log_path
            raise asyncio.CancelledError

    class FakeRigctldServer:
        def __init__(self, _radio, cfg, *, allow_not_ready=False):
            captured["rigctld_cfg"] = cfg

        async def start(self):
            return None

        async def stop(self):
            return None

    args = _web_cmd_args(web_bridge=None)
    args.managed_runtime = True
    args.auth_token = ""
    args.web_rigctld = True
    args.runtime_log_path = "/tmp/rigplane-managed.log"

    with (
        patch("rigplane.web.server.WebServer", FakeWebServer),
        patch("rigplane.rigctld.server.RigctldServer", FakeRigctldServer),
    ):
        assert await _cmd_web(radio, args) == 0

    cfg = captured["cfg"]
    assert cfg.auth_token == ""
    assert cfg.host == "127.0.0.1"
    assert cfg.emit_startup_event is True
    assert captured["runtime_log_path"] == "/tmp/rigplane-managed.log"
    rigctld_cfg = captured["rigctld_cfg"]
    assert rigctld_cfg.host == "127.0.0.1"


@pytest.mark.asyncio
async def test_cmd_web_plain_runtime_does_not_emit_startup_event() -> None:
    radio = AsyncMock()
    captured: dict[str, object] = {}

    class FakeWebServer:
        def __init__(self, _radio, cfg):
            captured["cfg"] = cfg
            self._runtime_log_path = None

        async def serve_forever(self, *, on_started=None):
            on_started()
            raise asyncio.CancelledError

    args = _web_cmd_args(web_bridge=None)
    args.managed_runtime = False
    args.auth_token = ""
    args.runtime_log_path = None

    with patch("rigplane.web.server.WebServer", FakeWebServer):
        assert await _cmd_web(radio, args) == 0

    assert captured["cfg"].emit_startup_event is False


@pytest.mark.asyncio
async def test_cli_web_no_loopback_graceful(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Auto bridge with no loopback device: warn and continue (no exit 1)."""
    from rigplane.audio_bridge import LoopbackNotFoundError

    radio = AsyncMock()

    class FakeWebServer:
        def __init__(self, _radio, cfg):
            self.radio = _radio
            self.cfg = cfg

        async def start_audio_bridge(self, **_kwargs):
            raise LoopbackNotFoundError("no loopback device found")

        async def serve_forever(self, *, on_started=None):
            on_started()
            raise asyncio.CancelledError

    args = _web_cmd_args(web_bridge="auto")
    with patch("rigplane.web.server.WebServer", FakeWebServer):
        rc = await _cmd_web(radio, args)

    assert rc == 0
    out = capsys.readouterr().out
    assert "loopback not found, bridge disabled" in out


@pytest.mark.asyncio
async def test_cli_web_unrelated_bridge_failure_surfaces(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Auto bridge with a non-loopback failure: surface the real error.

    Issue #1146 — generic ``Exception`` previously masked unrelated
    failures (unsupported radio audio, missing audio backend, runtime
    errors) as misleading "loopback not found" messages. The narrowed
    handler must keep serving (graceful) but expose the actual cause
    in logs and the bridge_info banner.
    """
    radio = AsyncMock()

    class FakeWebServer:
        def __init__(self, _radio, cfg):
            self.radio = _radio
            self.cfg = cfg

        async def start_audio_bridge(self, **_kwargs):
            raise RuntimeError(
                "Audio bridge is unavailable: active radio does not support "
                "audio streaming."
            )

        async def serve_forever(self, *, on_started=None):
            on_started()
            raise asyncio.CancelledError

    args = _web_cmd_args(web_bridge="auto")
    with (
        caplog.at_level("ERROR", logger="rigplane.cli"),
        patch("rigplane.web.server.WebServer", FakeWebServer),
    ):
        rc = await _cmd_web(radio, args)

    # Web server keeps running.
    assert rc == 0
    out = capsys.readouterr().out
    # Must NOT pretend the loopback driver is missing.
    assert "loopback not found, bridge disabled" not in out
    # Must mention the actual cause via logs and/or bridge banner.
    assert any(
        "non-loopback" in rec.message
        and "does not support audio streaming" in rec.message
        for rec in caplog.records
    ), f"expected non-loopback error log, got: {[r.message for r in caplog.records]}"


@pytest.mark.asyncio
async def test_cli_web_explicit_bridge_still_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Explicit --bridge=NonExistent must fail fast with clear error."""
    from rigplane.audio_bridge import LoopbackNotFoundError

    radio = AsyncMock()

    class FakeWebServer:
        def __init__(self, _radio, cfg):
            self.radio = _radio
            self.cfg = cfg

        async def start_audio_bridge(self, **_kwargs):
            raise LoopbackNotFoundError("device 'NonExistent' not found")

        async def serve_forever(self, *, on_started=None):
            on_started()
            raise asyncio.CancelledError

    args = _web_cmd_args(web_bridge="NonExistent")
    with patch("rigplane.web.server.WebServer", FakeWebServer):
        rc = await _cmd_web(radio, args)

    assert rc == 1
    captured = capsys.readouterr()
    assert "audio bridge failed" in captured.err
    assert "explicitly requested" in captured.err


@pytest.mark.asyncio
async def test_cmd_discover_found_and_not_found(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Mock discover functions to return immediately instead of waiting for real network timeouts
    with (
        patch(
            "rigplane.discovery.discover_lan_radios",
            AsyncMock(return_value=[{"host": "192.168.1.9", "remote_id": 0x1234ABCD}]),
        ),
        patch("rigplane.discovery.discover_serial_radios", AsyncMock(return_value=[])),
    ):
        rc_found = await _cmd_discover(None, None)
    assert rc_found == 0
    out = capsys.readouterr().out
    assert "192.168.1.9:" in out
    assert "LAN: 192.168.1.9" in out
    assert "Found 1 radio with 1 connection method:" in out

    with (
        patch("rigplane.discovery.discover_lan_radios", AsyncMock(return_value=[])),
        patch("rigplane.discovery.discover_serial_radios", AsyncMock(return_value=[])),
    ):
        rc_none = await _cmd_discover(None, None)
    assert rc_none == 0
    assert "No radios found." in capsys.readouterr().out


@pytest.mark.asyncio
async def test_cmd_discover_json_outputs_setup_payload(
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = SimpleNamespace(serial_only=False, lan_only=False, timeout=0.1, json=True)
    with (
        patch(
            "rigplane.discovery.discover_lan_radios",
            AsyncMock(return_value=[{"host": "192.168.55.40", "remote_id": 42}]),
        ),
        patch(
            "rigplane.discovery.discover_serial_radios",
            AsyncMock(
                return_value=[
                    RadioDiscoveryResult(
                        port="/dev/cu.usbmodem7610",
                        protocol="civ",
                        model="IC-7610",
                        profile_id="icom_ic7610",
                        baudrate=115200,
                        address=0x98,
                        description="IC-7610 USB",
                        hwid="USB VID:PID=10C4:EA60",
                    )
                ]
            ),
        ),
    ):
        rc = await _cmd_discover(None, args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "rigplane.discovery.v1"
    assert payload["radios"][0]["connections"][0]["type"] == "lan"
    assert payload["radios"][1]["connections"][0]["type"] == "serial"


@pytest.mark.asyncio
async def test_cmd_discover_json_preserves_usb_audio_resolution_metadata(
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = SimpleNamespace(serial_only=True, lan_only=False, timeout=0.1, json=True)
    with (
        patch("rigplane.discovery.discover_lan_radios", AsyncMock(return_value=[])),
        patch(
            "rigplane.discovery.discover_serial_radios",
            AsyncMock(
                return_value=[
                    RadioDiscoveryResult(
                        port="/dev/cu.usbserial-111120",
                        protocol="civ",
                        model="IC-7610",
                        profile_id="icom_ic7610",
                        baudrate=115200,
                        address=0x98,
                        description="Silicon Labs CP210x USB to UART Bridge",
                        hwid="USB VID:PID=10C4:EA60",
                        usb_audio={
                            "rx_device_index": 6,
                            "tx_device_index": 5,
                            "serial_port": "/dev/cu.usbserial-111120",
                            "location_prefix": 0x0111,
                        },
                    )
                ]
            ),
        ),
    ):
        rc = await _cmd_discover(None, args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    connection = payload["radios"][0]["connections"][0]
    assert connection["requiresCredentials"] is False
    assert connection["usbAudio"]["rxDeviceIndex"] == 6
    assert connection["usbAudio"]["serialPort"] == "/dev/cu.usbserial-111120"
    assert "password" not in str(payload).lower()


@pytest.mark.asyncio
async def test_cmd_discover_does_not_load_hamlib_without_explicit_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = SimpleNamespace(serial_only=True, lan_only=False, timeout=0.1, json=True)
    with (
        patch(
            "rigplane.discovery.discover_serial_radios",
            AsyncMock(return_value=[]),
        ),
        patch(
            "rigplane.backends.hamlib_models.load_hamlib_model_catalog",
            side_effect=AssertionError("Hamlib catalog must be opt-in"),
        ),
    ):
        rc = await _cmd_discover(None, args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "rigplane.discovery.v1"
    assert "hamlib" not in payload


@pytest.mark.asyncio
async def test_cmd_discover_hamlib_candidates_degrade_without_catalog_or_serial(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from rigplane.backends.hamlib_models import HamlibModelCatalog

    args = SimpleNamespace(
        serial_only=True,
        lan_only=False,
        timeout=0.1,
        json=True,
        hamlib_candidates=True,
        hamlib_validate=False,
    )
    degraded_catalog = HamlibModelCatalog(
        models={},
        degraded_reason="hamlib model list unavailable: tool not found",
    )
    with (
        patch(
            "rigplane.discovery.discover_serial_radios",
            AsyncMock(return_value=[]),
        ),
        patch(
            "rigplane.backends.hamlib_models.load_hamlib_model_catalog",
            return_value=degraded_catalog,
        ),
    ):
        rc = await _cmd_discover(None, args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    hamlib = payload["hamlib"]
    assert hamlib["schema"] == "rigplane.discovery.hamlib.v1"
    assert hamlib["catalog"]["available"] is False
    assert hamlib["candidates"] == []
    assert {message["code"] for message in hamlib["messages"]} == {
        "hamlibCatalogUnavailable",
        "noSerialCandidates",
    }


@pytest.mark.asyncio
async def test_cmd_discover_hamlib_serial_candidate_json_and_human_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata

    args = SimpleNamespace(
        serial_only=True,
        lan_only=False,
        timeout=0.1,
        json=False,
        hamlib_candidates=True,
        hamlib_validate=False,
    )
    catalog = HamlibModelCatalog(
        models={
            3073: HamlibModelMetadata(model_id=3073, name="Icom IC-7610"),
        },
        source_tool="rigctld",
    )
    with (
        patch(
            "rigplane.discovery.discover_serial_radios",
            AsyncMock(
                return_value=[
                    RadioDiscoveryResult(
                        port="/dev/cu.usbmodem7610",
                        protocol="civ",
                        model="IC-7610",
                        profile_id="icom_ic7610",
                        baudrate=115200,
                        address=0x98,
                    )
                ]
            ),
        ),
        patch(
            "rigplane.backends.hamlib_models.load_hamlib_model_catalog",
            return_value=catalog,
        ),
    ):
        rc = await _cmd_discover(None, args)

    assert rc == 0
    out = capsys.readouterr().out
    assert "Hamlib assisted discovery:" in out
    assert "medium confidence" in out
    assert "Evidence: hamlib_catalog model=catalog_match" in out
    assert "Next action: run_read_only_validation" in out


@pytest.mark.asyncio
async def test_cmd_discover_hamlib_validation_without_reported_number_is_medium(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A hint with no reported number never confirms: medium, not selectable."""
    from fake_rigctld import FakeRigctldServer, FakeRigctldState
    from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata

    catalog = HamlibModelCatalog(
        models={
            3073: HamlibModelMetadata(model_id=3073, name="Icom IC-7610"),
        },
        source_tool="rigctld",
    )
    async with FakeRigctldServer(
        state=FakeRigctldState(info="Model 3073 Icom IC-7610")
    ) as server:
        args = SimpleNamespace(
            serial_only=True,
            lan_only=False,
            timeout=0.1,
            json=True,
            hamlib_candidates=False,
            hamlib_validate=True,
            rigctld_host=server.host,
            rigctld_port=server.port,
            hamlib_model_id=3073,
        )
        with (
            patch(
                "rigplane.discovery.discover_serial_radios",
                AsyncMock(return_value=[]),
            ),
            patch(
                "rigplane.backends.hamlib_models.load_hamlib_model_catalog",
                return_value=catalog,
            ),
        ):
            rc = await _cmd_discover(None, args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    hamlib = payload["hamlib"]
    assert hamlib["validation"]["status"] == "partial"
    assert hamlib["validation"]["frequencyReadable"] is True
    assert hamlib["validation"]["modeReadable"] is True
    assert hamlib["summary"]["autoSelectableCount"] == 0
    assert hamlib["candidates"][0]["confidence"] == "medium"
    assert hamlib["candidates"][0]["autoSelectable"] is False
    assert set(server.commands_seen) <= {r"\get_info", "f", "m", r"\dump_state"}


def _use_recorded_hamlib_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the catalog loader's ``rigctld -l`` with the recorded 4.7.2 list."""
    import subprocess

    from rigplane.backends import hamlib_models

    model_list = (
        Path(__file__).parent / "fixtures" / "hamlib_rigctl_list_4_7_2.txt"
    ).read_text(encoding="utf-8")

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["shell"] is False
        return subprocess.CompletedProcess(args, 0, stdout=model_list, stderr="")

    monkeypatch.setattr("rigplane.backends.hamlib_models.subprocess.run", fake_run)
    monkeypatch.setattr(hamlib_models, "_CATALOG_CACHE", {})


@contextlib.contextmanager
def _serving_rigctld(
    state: FakeRigctldState, behavior: FakeRigctldBehavior | None = None
) -> Iterator[FakeRigctldServer]:
    """Serve a fake ``rigctld`` while ``run_main`` runs ``main()``.

    ``main()`` blocks this thread in its own ``asyncio.run``, so the server
    needs a loop of its own in a background thread.
    """
    server = FakeRigctldServer(state=state, behavior=behavior)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        asyncio.run_coroutine_threadsafe(server.start(), loop).result(timeout=5)
        yield server
    finally:
        asyncio.run_coroutine_threadsafe(server.stop(), loop).result(timeout=5)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def _discover_hamlib(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    server: FakeRigctldServer,
    *extra_args: str,
) -> dict[str, Any]:
    """Run ``rigplane --json discover --serial-only --hamlib-validate`` for real.

    ``main()`` would reconfigure the root logger with ``force=True`` (closing
    the pytest process's own handlers), so ``logging.basicConfig`` is a no-op
    here and the live handlers are never detached.
    """
    monkeypatch.setattr(
        "rigplane.discovery.discover_serial_radios", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(logging, "basicConfig", lambda *args, **kwargs: None)
    # These rows test what the replies mean, not the probe's read
    # deadline: a loaded host outran it although the fake does answer. Here
    # the deadline only ends a stuck run.
    monkeypatch.setattr(
        "rigplane.discovery.ProbeOptions",
        functools.partial(ProbeOptions, command_timeout=10.0, target_timeout=30.0),
    )
    run = run_main(
        [
            "--json",
            "discover",
            "--serial-only",
            "--hamlib-validate",
            "--rigctld-host",
            server.host,
            "--rigctld-port",
            str(server.port),
            *extra_args,
        ],
        monkeypatch,
        capsys,
    )
    assert run.exit_code == 0, run.stderr
    hamlib = json.loads(run.stdout)["hamlib"]
    assert isinstance(hamlib, dict)
    return hamlib


def test_cmd_discover_hamlib_validation_confirms_reported_number_through_main(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end through ``rigplane.cli.main`` with the documented flags.

    Only the catalog subprocess call is faked; parsing, probing, and the
    validation payload all run for real. No model hint is passed, and the
    endpoint names nothing in ``\\get_info``: the ``confirmed`` verdict rests
    on the reported number 3073 alone.
    """
    _use_recorded_hamlib_catalog(monkeypatch)
    state = FakeRigctldState(info="Generic serial CAT device", dump_state_model_id=3073)
    with _serving_rigctld(state) as server:
        hamlib = _discover_hamlib(monkeypatch, capsys, server)

    candidate = hamlib["candidates"][0]
    assert hamlib["validation"]["status"] == "confirmed"
    assert hamlib["validation"]["answered"] is True
    assert hamlib["validation"]["reportedModel"] == {
        "modelId": 3073,
        "name": "Icom IC-7300",
    }
    assert candidate["suggestedModel"] == "3073 Icom IC-7300"
    assert candidate["confidence"] == "high"
    assert candidate["autoSelectable"] is True
    # The reported number adds no ``observedIdentity`` key.
    assert set(candidate["observedIdentity"]) == {
        "rigctldEndpoint",
        "rigctldInfo",
        "frequency",
        "mode",
    }
    # The public payload names operations from the producer's typed contract.
    validation = hamlib["validation"]
    assert validation["safeOperations"] == list(SAFE_PROBE_OPERATIONS)
    assert {record["operation"] for record in validation["audit"]} <= set(
        get_args(AuditOperation)
    )
    assert set(server.commands_seen) <= {r"\get_info", "f", "m", r"\dump_state"}


def test_cmd_discover_hamlib_model_read_alone_is_partial_identity_evidence(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model read alone is identity evidence when ``\\get_info`` is refused."""
    _use_recorded_hamlib_catalog(monkeypatch)
    behavior = FakeRigctldBehavior(unsupported_commands={r"\get_info", "f", "m"})
    with _serving_rigctld(
        FakeRigctldState(info="None", dump_state_model_id=2037), behavior
    ) as server:
        hamlib = _discover_hamlib(monkeypatch, capsys, server)

    validation = hamlib["validation"]
    assert validation["status"] == "partial"
    assert validation["identityEvidence"] == "available"
    assert validation["frequencyReadable"] is False
    assert validation["modeReadable"] is False
    assert [
        record["operation"]
        for record in validation["audit"]
        if record["status"] == "ok"
    ] == ["read_model"]
    assert hamlib["candidates"][0]["confidence"] == "medium"


def test_cmd_discover_hamlib_catalog_without_tool_reports_null_source_tool(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No local rigctl/rigctld: the catalog block carries a null source tool."""
    from typing import get_args, get_type_hints

    from rigplane.backends.discovery import (
        HamlibCatalogPayload,
        build_hamlib_discovery_payload,
    )
    from rigplane.backends.hamlib_models import HamlibModelCatalog
    from rigplane.cli._discover_hamlib import print_hamlib_human

    catalog = HamlibModelCatalog(
        models={},
        degraded_reason="hamlib model list unavailable: tool not found",
    )
    assert catalog.source_tool is None
    payload = build_hamlib_discovery_payload(
        catalog=catalog,
        serial_radios=[],
        serial_scan_enabled=False,
        candidates_requested=False,
        validation_results=[],
    )
    assert payload["catalog"]["sourceTool"] is None
    hints = get_type_hints(HamlibCatalogPayload)
    assert type(None) in get_args(hints["sourceTool"])
    print_hamlib_human(payload)
    assert "unavailable" in capsys.readouterr().out


def test_cmd_discover_hamlib_model_read_alone_counts_as_answered(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the model read answers: the endpoint still counts as answered."""
    _use_recorded_hamlib_catalog(monkeypatch)
    behavior = FakeRigctldBehavior(unsupported_commands={r"\get_info", "f", "m"})
    with _serving_rigctld(
        FakeRigctldState(info="None", dump_state_model_id=3073), behavior
    ) as server:
        hamlib = _discover_hamlib(monkeypatch, capsys, server)

    validation = hamlib["validation"]
    assert validation["frequencyReadable"] is False
    assert validation["modeReadable"] is False
    assert validation["identityEvidence"] == "available"
    assert validation["answered"] is True
    assert validation["reportedModel"] == {
        "modelId": 3073,
        "name": "Icom IC-7300",
    }


def test_cmd_discover_hamlib_hint_disagreeing_with_reported_number_keeps_both(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--hamlib-model-id`` naming another model than the reported number."""
    _use_recorded_hamlib_catalog(monkeypatch)
    state = FakeRigctldState(info="None", dump_state_model_id=2037)
    with _serving_rigctld(state) as server:
        hamlib = _discover_hamlib(
            monkeypatch, capsys, server, "--hamlib-model-id", "3073"
        )

    candidates = hamlib["candidates"]
    assert [candidate["suggestedModel"] for candidate in candidates] == [
        "3073 Icom IC-7300",
        "2037 Kenwood TS-590SG",
    ]
    assert {candidate["confidence"] for candidate in candidates} == {"medium"}
    assert {candidate["safeNextAction"] for candidate in candidates} == {
        "confirm_model"
    }
    assert {candidate["autoSelectable"] for candidate in candidates} == {False}
    assert hamlib["summary"] == {
        "candidateCount": 2,
        "highConfidenceCount": 0,
        "autoSelectableCount": 0,
    }
    for candidate in candidates:
        mismatch = [
            item
            for item in candidate["evidence"]
            if item["kind"] == "rigctld_dump_state"
        ]
        # A plain status; no evidence text carries the raw reported number.
        assert [item["status"] for item in mismatch] == ["mismatch"]
        assert all("detail" not in item for item in mismatch)


def test_cmd_discover_hamlib_matching_hint_confirms_and_autoselects(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--hamlib-model-id`` naming the reported number confirms the endpoint."""
    _use_recorded_hamlib_catalog(monkeypatch)
    state = FakeRigctldState(info="Generic serial CAT device", dump_state_model_id=3073)
    with _serving_rigctld(state) as server:
        hamlib = _discover_hamlib(
            monkeypatch, capsys, server, "--hamlib-model-id", "3073"
        )

    candidate = hamlib["candidates"][0]
    assert len(hamlib["candidates"]) == 1
    assert candidate["suggestedModel"] == "3073 Icom IC-7300"
    assert candidate["confidence"] == "high"
    assert candidate["safeNextAction"] == "read_only_probe_confirmed"
    assert candidate["autoSelectable"] is True
    assert hamlib["validation"]["status"] == "confirmed"
    assert hamlib["summary"]["autoSelectableCount"] == 1


def test_cmd_discover_hamlib_unlisted_hint_disagreement_stays_manual(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hint outside the catalog never confirms the reported number.

    The same endpoint as the matching-hint case, but the hint names a model
    id the catalog does not list. Ranking reaches the operator-hint agreement
    check with a single candidate and withholds confirmation: without that
    check the endpoint would read ``confirmed`` and auto-selectable.
    """
    _use_recorded_hamlib_catalog(monkeypatch)
    state = FakeRigctldState(info="Generic serial CAT device", dump_state_model_id=3073)
    with _serving_rigctld(state) as server:
        hamlib = _discover_hamlib(
            monkeypatch, capsys, server, "--hamlib-model-id", "99999"
        )

    candidate = hamlib["candidates"][0]
    assert len(hamlib["candidates"]) == 1
    assert candidate["suggestedModel"] == "3073 Icom IC-7300"
    assert candidate["confidence"] == "medium"
    assert candidate["safeNextAction"] == "confirm_model"
    assert candidate["autoSelectable"] is False
    assert hamlib["validation"]["status"] == "partial"
    assert hamlib["summary"]["autoSelectableCount"] == 0


@pytest.mark.parametrize(
    ("command", "reply", "unreadable"),
    [
        ("f", None, "frequencyReadable"),
        ("m", None, "modeReadable"),
        ("m", b"3\n2400\n", "modeReadable"),
    ],
    ids=["f-refused", "m-refused", "m-numeric"],
)
def test_cmd_discover_hamlib_required_read_failing_stays_unconfirmed(
    command: str,
    reply: bytes | None,
    unreadable: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A known model number confirms nothing while ``f`` or ``m`` does not read."""
    _use_recorded_hamlib_catalog(monkeypatch)
    behavior = (
        FakeRigctldBehavior(unsupported_commands={command})
        if reply is None
        else FakeRigctldBehavior(malformed_responses={command: reply})
    )
    state = FakeRigctldState(info="None", dump_state_model_id=3073)
    with _serving_rigctld(state, behavior) as server:
        hamlib = _discover_hamlib(monkeypatch, capsys, server)

    candidate = hamlib["candidates"][0]
    assert candidate["suggestedModel"] == "3073 Icom IC-7300"
    assert candidate["confidence"] == "medium"
    assert candidate["autoSelectable"] is False
    assert hamlib["summary"]["autoSelectableCount"] == 0
    assert hamlib["validation"][unreadable] is False
    assert hamlib["validation"]["status"] == "partial"


@pytest.mark.asyncio
async def test_cmd_discover_hamlib_validation_audit_shows_failed_read_model(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without a usable number the validation payload still says why.

    ``build_hamlib_discovery_payload`` is shared by every consumer, and its
    ``validation.audit`` carries the failed ``read_model`` record; whether the
    desktop app saves such an endpoint is its own decision.
    """
    from fake_rigctld import FakeRigctldServer, FakeRigctldState
    from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata

    catalog = HamlibModelCatalog(
        models={
            1: HamlibModelMetadata(model_id=1, name="Dummy"),
            2037: HamlibModelMetadata(model_id=2037, name="TS-590SG"),
            1036: HamlibModelMetadata(model_id=1036, name="FT-891"),
        },
        source_tool="rigctld",
    )
    async with FakeRigctldServer(state=FakeRigctldState(info="None")) as server:
        args = SimpleNamespace(
            serial_only=True,
            lan_only=False,
            timeout=0.1,
            json=True,
            hamlib_candidates=False,
            hamlib_validate=True,
            rigctld_host=server.host,
            rigctld_port=server.port,
            hamlib_model_id=None,
        )
        with (
            patch(
                "rigplane.discovery.discover_serial_radios",
                AsyncMock(return_value=[]),
            ),
            patch(
                "rigplane.backends.hamlib_models.load_hamlib_model_catalog",
                return_value=catalog,
            ),
        ):
            rc = await _cmd_discover(None, args)

    assert rc == 0
    hamlib = json.loads(capsys.readouterr().out)["hamlib"]
    read_model_records = [
        record
        for record in hamlib["validation"]["audit"]
        if record["operation"] == "read_model"
    ]
    assert len(read_model_records) == 1
    assert read_model_records[0]["status"] != "ok"


@pytest.mark.asyncio
async def test_cmd_discover_hamlib_validation_keeps_ambiguous_candidates_manual(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fake_rigctld import FakeRigctldServer, FakeRigctldState
    from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata

    catalog = HamlibModelCatalog(
        models={
            3073: HamlibModelMetadata(model_id=3073, name="Icom IC-7610"),
            3074: HamlibModelMetadata(model_id=3074, name="Icom IC-7600"),
        },
        source_tool="rigctld",
    )
    async with FakeRigctldServer(state=FakeRigctldState(info="Icom")) as server:
        args = SimpleNamespace(
            serial_only=True,
            lan_only=False,
            timeout=0.1,
            json=True,
            hamlib_candidates=False,
            hamlib_validate=True,
            rigctld_host=server.host,
            rigctld_port=server.port,
            hamlib_model_id=None,
        )
        with (
            patch(
                "rigplane.discovery.discover_serial_radios",
                AsyncMock(return_value=[]),
            ),
            patch(
                "rigplane.backends.hamlib_models.load_hamlib_model_catalog",
                return_value=catalog,
            ),
        ):
            rc = await _cmd_discover(None, args)

    assert rc == 0
    hamlib = json.loads(capsys.readouterr().out)["hamlib"]
    assert [candidate["confidence"] for candidate in hamlib["candidates"]] == [
        "medium",
        "medium",
    ]
    assert {candidate["safeNextAction"] for candidate in hamlib["candidates"]} == {
        "confirm_model"
    }
    assert hamlib["summary"]["autoSelectableCount"] == 0
    assert {candidate["autoSelectable"] for candidate in hamlib["candidates"]} == {
        False
    }
    assert set(server.commands_seen) <= {r"\get_info", "f", "m", r"\dump_state"}


async def _hamlib_validation_json(
    capsys: pytest.CaptureFixture[str],
    catalog: object,
    *,
    host: str,
    port: int,
    model_id: int | None,
) -> dict[str, Any]:
    """The ``hamlib`` object of ``discover --json --hamlib-validate``.

    Only the catalog lookup is faked: the probe and the payload run for real
    against *host*:*port*, with *model_id* as the operator's selection.
    """
    args = SimpleNamespace(
        serial_only=True,
        lan_only=False,
        timeout=0.1,
        json=True,
        hamlib_candidates=False,
        hamlib_validate=True,
        rigctld_host=host,
        rigctld_port=port,
        hamlib_model_id=model_id,
    )
    with (
        patch(
            "rigplane.discovery.discover_serial_radios",
            AsyncMock(return_value=[]),
        ),
        patch(
            "rigplane.backends.hamlib_models.load_hamlib_model_catalog",
            return_value=catalog,
        ),
    ):
        assert await _cmd_discover(None, args) == 0
    return json.loads(capsys.readouterr().out)["hamlib"]


@pytest.mark.asyncio
async def test_cmd_discover_hamlib_validation_reports_number_other_than_selected(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The endpoint reports 2 while the operator selected 3073.

    Both facts travel as they are: the number the endpoint gave, and nothing
    reconciled with the selection. Nothing is confirmed; whether the selected
    model may be saved anyway is the desktop app's decision.
    """
    from typing import get_type_hints

    from fake_rigctld import FakeRigctldServer, FakeRigctldState
    from rigplane.backends.discovery import HamlibValidationPayload
    from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata

    catalog = HamlibModelCatalog(
        models={
            2: HamlibModelMetadata(model_id=2, name="Hamlib NET rigctl"),
            3073: HamlibModelMetadata(model_id=3073, name="Icom IC-7300"),
        },
        source_tool="rigctld",
    )
    async with FakeRigctldServer(
        state=FakeRigctldState(info="None", dump_state_model_id=2)
    ) as server:
        hamlib = await _hamlib_validation_json(
            capsys, catalog, host=server.host, port=server.port, model_id=3073
        )

    validation = hamlib["validation"]
    assert validation["reportedModel"] == {"modelId": 2, "name": "Hamlib NET rigctl"}
    assert validation["answered"] is True
    assert validation["status"] != "confirmed"
    # Every key the payload carried before, plus the two new ones, and the
    # declared contract names exactly those keys.
    assert set(validation) == {
        "status",
        "readOnly",
        "safeOperations",
        "targetRefs",
        "frequencyReadable",
        "modeReadable",
        "identityEvidence",
        "audit",
        "reportedModel",
        "answered",
    }
    assert set(validation) == set(get_type_hints(HamlibValidationPayload))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "with_catalog", [True, False], ids=["not-in-catalog", "no-catalog"]
)
async def test_cmd_discover_hamlib_validation_reports_number_no_catalog_names(
    capsys: pytest.CaptureFixture[str],
    with_catalog: bool,
) -> None:
    """A number the catalog does not have, or no catalog at all, is still reported."""
    from fake_rigctld import FakeRigctldServer, FakeRigctldState
    from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata

    catalog = (
        HamlibModelCatalog(
            models={3073: HamlibModelMetadata(model_id=3073, name="Icom IC-7300")},
            source_tool="rigctld",
        )
        if with_catalog
        else HamlibModelCatalog(
            models={}, degraded_reason="hamlib model list unavailable: tool not found"
        )
    )
    async with FakeRigctldServer(
        state=FakeRigctldState(info="None", dump_state_model_id=9999)
    ) as server:
        hamlib = await _hamlib_validation_json(
            capsys, catalog, host=server.host, port=server.port, model_id=None
        )

    assert hamlib["validation"]["reportedModel"] == {"modelId": 9999, "name": None}
    assert hamlib["validation"]["answered"] is True
    assert hamlib["validation"]["status"] != "confirmed"


@pytest.mark.asyncio
async def test_cmd_discover_hamlib_validation_reports_no_number(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The endpoint refuses ``\\dump_state``: no number, but the reads answered."""
    from fake_rigctld import FakeRigctldServer, FakeRigctldState
    from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata

    catalog = HamlibModelCatalog(
        models={3073: HamlibModelMetadata(model_id=3073, name="Icom IC-7300")},
        source_tool="rigctld",
    )
    async with FakeRigctldServer(state=FakeRigctldState(info="None")) as server:
        hamlib = await _hamlib_validation_json(
            capsys, catalog, host=server.host, port=server.port, model_id=3073
        )

    assert hamlib["validation"]["reportedModel"] is None
    assert hamlib["validation"]["answered"] is True


@pytest.mark.asyncio
async def test_cmd_discover_hamlib_validation_nothing_listening_is_unanswered(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing answers at the address: no read was answered, nothing to report."""
    import socket

    from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata

    catalog = HamlibModelCatalog(
        models={3073: HamlibModelMetadata(model_id=3073, name="Icom IC-7300")},
        source_tool="rigctld",
    )
    # A bound socket that never listens: the stack itself refuses the
    # connection on every host, and no other process can take the port
    # mid-test (MOR-5534).
    silent = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        silent.bind(("127.0.0.1", 0))
        hamlib = await _hamlib_validation_json(
            capsys,
            catalog,
            host="127.0.0.1",
            port=silent.getsockname()[1],
            model_id=3073,
        )
    finally:
        silent.close()

    validation = hamlib["validation"]
    assert validation["answered"] is False
    assert validation["reportedModel"] is None
    assert validation["status"] == "unconfirmed"


def test_print_hamlib_human_shows_reported_model(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The human validation block names the reported number when there is one."""
    from rigplane.backends.discovery import (
        HamlibDiscoveryPayload,
        ProbeAuditRecord,
        ProbeResult,
        build_hamlib_discovery_payload,
    )
    from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata
    from rigplane.cli._discover_hamlib import print_hamlib_human

    catalog = HamlibModelCatalog(
        models={3073: HamlibModelMetadata(model_id=3073, name="Icom IC-7300")},
        source_tool="rigctld",
    )

    def payload_for(reported_model_id: int | None) -> HamlibDiscoveryPayload:
        result = ProbeResult(
            target_ref="rigctld:0123456789ab",
            candidates=[],
            audit=[
                ProbeAuditRecord(
                    target_ref="rigctld:0123456789ab",
                    operation="read_model",
                    status="ok",
                    duration_ms=1,
                    detail="readable",
                )
            ],
            reported_model_id=reported_model_id,
        )
        return build_hamlib_discovery_payload(
            catalog=catalog,
            serial_radios=[],
            serial_scan_enabled=False,
            candidates_requested=False,
            validation_results=[result],
        )

    print_hamlib_human(payload_for(3073))
    assert "Reported model: 3073 (Icom IC-7300)" in capsys.readouterr().out

    print_hamlib_human(payload_for(None))
    assert "Reported model" not in capsys.readouterr().out


def test_main_branches(monkeypatch, capsys: pytest.CaptureFixture[str]) -> None:
    class DummyParser:
        def __init__(self, args):
            self._args = args
            self.help_called = False

        def parse_args(self):
            return self._args

        def print_help(self):
            self.help_called = True

    def fake_run(coro):
        coro.close()
        return 3

    parser_help = DummyParser(SimpleNamespace(command=None))
    with (
        patch("rigplane.cli._build_parser", return_value=parser_help),
        patch("rigplane.cli.logging.basicConfig") as basic_cfg,
        patch("rigplane.cli.sys.exit", side_effect=SystemExit) as sys_exit,
    ):
        monkeypatch.setenv("ICOM_DEBUG", "1")
        with pytest.raises(SystemExit):
            main()
    assert parser_help.help_called
    assert basic_cfg.call_args.kwargs["level"] == __import__("logging").DEBUG
    sys_exit.assert_called_once_with(0)

    parser_discover = DummyParser(SimpleNamespace(command="discover"))
    with (
        patch("rigplane.cli._build_parser", return_value=parser_discover),
        patch("rigplane.cli.asyncio.run", side_effect=fake_run),
        patch("rigplane.cli.sys.exit", side_effect=SystemExit) as sys_exit,
    ):
        with pytest.raises(SystemExit):
            main()
    sys_exit.assert_called_once_with(3)

    parser_proxy = DummyParser(
        SimpleNamespace(command="proxy", radio="1.2.3.4", listen="0.0.0.0", port=50001),
    )
    with (
        patch("rigplane.cli._build_parser", return_value=parser_proxy),
        patch("rigplane.proxy.run_proxy", new_callable=AsyncMock),
        patch("rigplane.cli.asyncio.run", side_effect=fake_run),
        patch("rigplane.cli.sys.exit", side_effect=SystemExit) as sys_exit,
    ):
        with pytest.raises(SystemExit):
            main()
    sys_exit.assert_called_once_with(0)

    # Test KeyboardInterrupt handling — main() for 'status' uses
    # loop.run_until_complete(_run(args)) → os._exit(), so we mock
    # _run to raise KeyboardInterrupt and os._exit to capture the exit code.
    async def _raise_interrupt(*a, **kw):
        raise KeyboardInterrupt

    parser_run = DummyParser(SimpleNamespace(command="status", timeout=5))
    captured_exit = []
    with (
        patch("rigplane.cli._build_parser", return_value=parser_run),
        patch("rigplane.cli._run", side_effect=_raise_interrupt),
        patch(
            "rigplane.cli.os._exit",
            side_effect=lambda c: (
                captured_exit.append(c) or (_ for _ in ()).throw(SystemExit(c))
            ),
        ),
    ):
        with pytest.raises(SystemExit):
            main()
    assert captured_exit == [130]


@pytest.mark.asyncio
async def test_cmd_tuner_get(capsys: pytest.CaptureFixture[str]) -> None:
    radio = AsyncMock()
    radio.get_tuner_status = AsyncMock(return_value=1)
    assert await _cmd_tuner(radio, argparse.Namespace(action=None, json=False)) == 0
    assert "ON" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_cmd_tuner_set_on_off_tune(capsys: pytest.CaptureFixture[str]) -> None:
    radio = AsyncMock()
    radio.set_tuner_status = AsyncMock()

    assert await _cmd_tuner(radio, argparse.Namespace(action="on", json=False)) == 0
    radio.set_tuner_status.assert_awaited_with(1)
    assert await _cmd_tuner(radio, argparse.Namespace(action="off", json=False)) == 0
    radio.set_tuner_status.assert_awaited_with(0)
    assert await _cmd_tuner(radio, argparse.Namespace(action="tune", json=False)) == 0
    radio.set_tuner_status.assert_awaited_with(2)
    out = capsys.readouterr().out
    assert "ON" in out
    assert "OFF" in out
    assert "TUNING" in out


@pytest.mark.asyncio
async def test_cmd_tuner_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    radio = AsyncMock()
    radio.get_tuner_status = AsyncMock(return_value=0)
    radio.set_tuner_status = AsyncMock()

    assert await _cmd_tuner(radio, argparse.Namespace(action=None, json=True)) == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {"tuner_status": 0, "label": "OFF"}

    assert await _cmd_tuner(radio, argparse.Namespace(action="on", json=True)) == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {"tuner_status": 1, "label": "ON"}

    assert await _cmd_tuner(radio, argparse.Namespace(action="tune", json=True)) == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {"tuner_status": 2, "label": "TUNING"}


# ---------------------------------------------------------------------------
# _cmd_audio_bridge — Task 3
# ---------------------------------------------------------------------------

import rigplane.audio_bridge as _ab_mod  # noqa: E402
from rigplane.cli import _cmd_audio_bridge  # noqa: E402


def _fake_bridge_cls(start_err: Exception | None = None) -> type:
    """Return a fake AudioBridge class for testing."""
    start_mock = AsyncMock(side_effect=start_err)
    stop_mock = AsyncMock()
    init_kwargs: list[dict[str, object]] = []
    _stats = {
        "running": False,
        "rx_frames": 5,
        "tx_frames": 3,
        "rx_drops": 0,
        "uptime_seconds": 1.0,
        "rx_interval_ms": 20.0,
        "tx_interval_ms": 20.0,
        "buffer_size": 5,
    }

    class _FakeBridge:
        start = start_mock
        stop = stop_mock

        def __init__(self, *_a: object, **_kw: object) -> None:
            init_kwargs.append(_kw)

        @property
        def stats(self) -> dict:
            return _stats

    _FakeBridge._start_mock = start_mock  # type: ignore[attr-defined]
    _FakeBridge._stop_mock = stop_mock  # type: ignore[attr-defined]
    _FakeBridge._init_kwargs = init_kwargs  # type: ignore[attr-defined]
    return _FakeBridge


@pytest.mark.asyncio
async def test_cmd_audio_bridge_list_devices() -> None:
    """--list-devices prints available audio devices and exits 0."""
    radio = MagicMock()
    args = argparse.Namespace(list_devices=True, device=None, rx_only=False)
    fake_devices = [
        {
            "name": "Built-in Output",
            "index": 0,
            "max_input_channels": 0,
            "max_output_channels": 2,
        },
        {
            "name": "BlackHole 2ch",
            "index": 1,
            "max_input_channels": 2,
            "max_output_channels": 2,
        },
    ]
    with patch.object(_ab_mod, "list_audio_devices", return_value=fake_devices):
        result = await _cmd_audio_bridge(radio, args)
    assert result == 0


@pytest.mark.asyncio
async def test_cmd_audio_bridge_list_devices_import_error() -> None:
    """--list-devices returns 1 when sounddevice is not installed."""
    radio = MagicMock()
    args = argparse.Namespace(list_devices=True, device=None, rx_only=False)

    with patch.object(
        _ab_mod, "list_audio_devices", side_effect=ImportError("sounddevice required")
    ):
        result = await _cmd_audio_bridge(radio, args)
    assert result == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["audio", "web", "deferred-web"])
@pytest.mark.parametrize("with_gain", [False, True], ids=["identity", "gain"])
async def test_cli_bridge_gain_flags_reach_playback_and_transmitted_pcm(
    monkeypatch: pytest.MonkeyPatch, route: str, with_gain: bool
) -> None:
    """Parse and dispatch real CLI commands through real server/bridge lifetimes."""
    import rigplane.audio.bridge as bridge_module
    import rigplane.cli as cli
    from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo, FakeAudioBackend
    from rigplane.audio.lan_stream import AudioPacket
    from rigplane.audio_bridge import SAMPLES_PER_FRAME
    from rigplane.core.radio_protocol import RadioIdentity, RadioIdentityStatus
    from rigplane.web.server import WebServer
    from test_managed_tx_web_projection import _GatePort, _gate_authority
    from test_web_audio_tx_session import _SessionLanRadio

    deferred = route == "deferred-web"
    serving = asyncio.Event()
    servers: list[WebServer] = []
    managed = _gate_authority()
    backend = FakeAudioBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(1),
                name="Loopback",
                input_channels=2,
                output_channels=2,
            )
        ]
    )

    class Poller:
        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    class Radio(_SessionLanRadio):
        control_connected = radio_ready = True

        def __init__(self) -> None:
            super().__init__()
            self.connected = not deferred
            self.connection_identity = RadioIdentity(RadioIdentityStatus.CHECKING)

        async def __aenter__(self) -> Radio:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            pass

        def create_state_poller(self, **_kwargs: object) -> Poller:
            return Poller()

    class Listener:
        sockets = [SimpleNamespace(getsockname=lambda: ("127.0.0.1", 8080))]

        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    radio = Radio()

    async def listen(callback, **_kwargs: object) -> Listener:
        server = callback.__self__
        servers.append(server)
        # Replace only the Core actuator; the server's TX predicate stays real.
        server._production_managed_tx_port = _GatePort(managed)
        if deferred:
            assert server._audio_bridge is None
            assert server._deferred_bridge_start is not None
            radio.connected = True  # the held native identity read has answered
        return Listener()

    async def no_cache(_provider) -> dict[str, str]:
        return {"status": "missing"}

    async def config(_args: argparse.Namespace) -> LanBackendConfig:
        return LanBackendConfig(host="127.0.0.1")

    def installed_signal_handlers(_loop, _callback) -> None:
        serving.set()

    async def until(predicate) -> None:
        async with asyncio.timeout(2):
            while not predicate():
                if task.done():
                    assert await task == 0, "CLI exited before PCM reached its sink"
                    pytest.fail("CLI exited before PCM reached its sink")
                await asyncio.sleep(0)

    monkeypatch.setattr(bridge_module, "PortAudioBackend", lambda: backend)
    monkeypatch.setattr(cli, "_build_backend_config", config)
    monkeypatch.setattr(cli, "create_radio", lambda _config: radio)
    monkeypatch.setattr(cli, "guards_backend", lambda _config: False)
    monkeypatch.setattr(cli, "check_ports_available", lambda _bindings: None)
    # Core composition installation is outside this CLI gain contract. The
    # accepting authority above is attached at the fake TCP-listener boundary.
    monkeypatch.setattr(cli, "ManagedTxComposition", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "install_managed_tx_composition", lambda *_a: None)
    monkeypatch.setattr(
        "rigplane._platformdirs_migration.migrate_legacy_platformdirs", lambda: None
    )
    monkeypatch.setattr("rigplane.web.eibi.EiBiProvider.load_cache", no_cache)
    monkeypatch.setattr("rigplane.web.web_startup.asyncio.start_server", listen)
    monkeypatch.setattr(
        "rigplane.web.server._install_shutdown_signal_handlers",
        installed_signal_handlers,
    )
    if route == "audio":
        argv = ["audio", "bridge", "--device", "Loopback"]
        gain_prefix = "--"
    else:
        argv = ["web", "--no-rigctld", "--no-discovery", "--bridge"]
        if not deferred:
            argv.append("Loopback")
        gain_prefix = "--bridge-"
    # Omit flags for the identity case so argparse's public defaults are tested.
    if with_gain:
        argv += [
            f"{gain_prefix}input-gain-db=6.020599913279624",
            f"{gain_prefix}output-gain-db=-6.020599913279624",
        ]
    args = _build_parser().parse_args(argv)
    task = asyncio.create_task(_run(args))
    try:
        from test_audio_bridge import _echo_tail_frame_count

        if route != "audio":
            await asyncio.wait_for(serving.wait(), timeout=2)
        await until(lambda: backend.rx_streams and backend.rx_streams[0].running)
        frame = b"\xd0\x07\x30\xf8" * (SAMPLES_PER_FRAME // 2)  # +2000, -2000
        # Gate closed: received audio reaches the cable (MOR-4935 holds it
        # off while the radio is keyed).
        radio.audio_bus._on_opus_packet(AudioPacket(ident=0x80, send_seq=1, data=frame))
        await until(lambda: backend.tx_streams[0].written_frames)
        playback = (
            b"\xe8\x03\x18\xfc" * (SAMPLES_PER_FRAME // 2) if with_gain else frame
        )
        assert backend.tx_streams[0].written_frames == [playback]
        # Gate open: the first 0.30 s of captured audio after the key is
        # dropped, so feed the echo-tail frames before the asserted one.
        await managed.ptt_down("web")
        await until(lambda: radio.state == "transmitting")
        bridge = servers[0]._audio_bridge if servers else None
        if bridge is not None and bridge._tx_gate is not None:
            backend.rx_streams[0].inject_frame(frame)
            await until(lambda: bridge._tx_gate_echo_budget_bytes > 0)
            for _ in range(_echo_tail_frame_count() - 1):
                backend.rx_streams[0].inject_frame(frame)
            await until(
                lambda: (
                    bridge._tx_queue.empty() and bridge._tx_gate_echo_budget_bytes <= 0
                )
            )
        backend.rx_streams[0].inject_frame(frame)
        await until(lambda: radio.pushed)
        transmitted = (
            b"\xa0\x0f\x60\xf0" * (SAMPLES_PER_FRAME // 2) if with_gain else frame
        )
        assert radio.pushed == [transmitted]
    finally:
        task.cancel()
        try:
            assert await asyncio.wait_for(task, timeout=2) == 0
        finally:
            for server in servers:
                await server.stop()
            await managed.ptt_up("web")
            await managed.close()
    assert radio.state == "idle"
    assert not backend.rx_streams[0].running
    assert not backend.tx_streams[0].running


@pytest.mark.asyncio
async def test_cmd_audio_bridge_device_not_found() -> None:
    """Returns exit code 1 when virtual audio device is not found."""
    radio = _make_audio_capable_mock(MagicMock())
    args = argparse.Namespace(list_devices=False, device="NonExistent", rx_only=False)

    fake_cls = _fake_bridge_cls(
        start_err=RuntimeError("Virtual audio device not found")
    )
    with patch.object(_ab_mod, "AudioBridge", fake_cls):
        result = await _cmd_audio_bridge(radio, args)
    assert result == 1

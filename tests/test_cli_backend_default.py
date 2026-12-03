"""MOR-3858: the default backend follows the profile's transports.

A CI-V radio whose profile has no LAN interface (IC-7300, X6200) must not
scan the network when no ``--serial-port`` is given; it uses USB discovery.
LAN-capable profiles (IC-7610, IC-705, G7250 added in MOR-4436) keep ``lan``:
a bare ``--model`` on a LAN-capable radio scans the LAN, not USB. An explicit
``--host`` still means LAN. The facts come from the profile (``has_lan``),
never from a model name. The real fix (USB-first for the G7250) is MOR-4437.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from cli_main_harness import FREQ_HZ, run_main

from rigplane import cli
from rigplane.backends.config import LanBackendConfig, SerialBackendConfig
from rigplane.cli import _build_backend_config, _build_parser
from rigplane.discovery import RadioDiscoveryResult
from rigplane.rig_loader import discover_available_rigs


@pytest.fixture(autouse=True)
def _no_ambient_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ICOM_HOST", raising=False)


def _scan_serial_finds(
    monkeypatch: pytest.MonkeyPatch, device: str = "/dev/ttyUSB9"
) -> None:
    async def _serial(*, model: str | None) -> tuple[str, int | None]:
        return device, 115200

    async def _no_lan(**_kwargs: object) -> str:
        pytest.fail("a profile without LAN must not scan the network")

    monkeypatch.setattr(cli, "_auto_discover_serial", _serial)
    monkeypatch.setattr(cli, "_auto_discover_lan", _no_lan)


def test_the_models_used_below_have_the_profile_facts_the_tests_rely_on() -> None:
    rigs = discover_available_rigs(cli._rigs_dir())
    assert [rigs[m].has_lan for m in ("IC-7300", "X6200")] == [False, False]
    assert [rigs[m].has_lan for m in ("IC-7610", "IC-705")] == [True, True]
    assert rigs["G7250"].has_lan is True


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7300", "X6200"])
async def test_civ_radio_without_lan_defaults_to_serial(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scan_serial_finds(monkeypatch)
    args = _build_parser().parse_args(["--model", model, "status"])
    config = await _build_backend_config(args)
    assert isinstance(config, SerialBackendConfig)
    assert config.device == "/dev/ttyUSB9"
    assert config.model == model


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7610", "IC-705", "G7250"])
async def test_civ_radio_with_lan_keeps_lan_without_serial_port(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _lan(**_kwargs: object) -> str:
        return "192.168.1.77"

    async def _no_serial() -> tuple[str, int | None]:
        pytest.fail("a LAN-capable profile must not scan serial ports")

    monkeypatch.setattr(cli, "_auto_discover_lan", _lan)
    monkeypatch.setattr(cli, "_auto_discover_serial", _no_serial)
    args = _build_parser().parse_args(["--model", model, "status"])
    config = await _build_backend_config(args)
    assert isinstance(config, LanBackendConfig)
    assert config.host == "192.168.1.77"


@pytest.mark.asyncio
async def test_g7250_with_explicit_serial_port_uses_serial_without_scanning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4436: an explicit --serial-port pins the G7250 to the serial backend."""

    async def _no_lan(**_kwargs: object) -> str:
        pytest.fail("an explicit --serial-port must not scan the LAN")

    async def _no_serial() -> tuple[str, int | None]:
        pytest.fail("an explicit --serial-port must not scan serial ports")

    monkeypatch.setattr(cli, "_auto_discover_lan", _no_lan)
    monkeypatch.setattr(cli, "_auto_discover_serial", _no_serial)
    args = _build_parser().parse_args(
        ["--model", "G7250", "--serial-port", "/dev/ttyUSB3", "status"]
    )
    config = await _build_backend_config(args)
    assert isinstance(config, SerialBackendConfig)
    assert config.device == "/dev/ttyUSB3"
    assert config.baudrate == 115200


@pytest.mark.asyncio
async def test_g7250_with_explicit_host_uses_lan_without_scanning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4436: an explicit --host pins the G7250 to the LAN backend."""

    async def _no_lan(**_kwargs: object) -> str:
        pytest.fail("an explicit --host must not scan the LAN")

    async def _no_serial() -> tuple[str, int | None]:
        pytest.fail("an explicit --host must not scan serial ports")

    monkeypatch.setattr(cli, "_auto_discover_lan", _no_lan)
    monkeypatch.setattr(cli, "_auto_discover_serial", _no_serial)
    args = _build_parser().parse_args(
        ["--model", "G7250", "--host", "192.168.55.15", "status"]
    )
    config = await _build_backend_config(args)
    assert isinstance(config, LanBackendConfig)
    assert config.host == "192.168.55.15"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7610", "IC-705"])
async def test_explicit_host_on_a_lan_capable_profile_is_lan(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scan_serial_finds(monkeypatch)
    args = _build_parser().parse_args(["--model", model, "--host", "1.2.3.4", "status"])
    config = await _build_backend_config(args)
    assert isinstance(config, LanBackendConfig)
    assert config.host == "1.2.3.4"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7300", "X6200"])
async def test_explicit_host_still_means_lan_even_without_a_lan_profile(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit --host is the operator's choice and is not second-guessed."""
    _scan_serial_finds(monkeypatch)
    args = _build_parser().parse_args(["--model", model, "--host", "1.2.3.4", "status"])
    config = await _build_backend_config(args)
    assert isinstance(config, LanBackendConfig)


@pytest.mark.asyncio
async def test_serial_radio_with_no_port_found_gives_a_clear_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def _none_found() -> list[object]:
        return []

    async def _no_lan(**_kwargs: object) -> str:
        pytest.fail("a profile without LAN must not scan the network")

    monkeypatch.setattr("rigplane.discovery.discover_serial_radios", _none_found)
    monkeypatch.setattr(cli, "_auto_discover_lan", _no_lan)
    args = _build_parser().parse_args(["--model", "IC-7300", "status"])
    with pytest.raises(SystemExit) as excinfo:
        await _build_backend_config(args)
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "no radios found on serial ports" in err
    assert "--serial-port" in err


@pytest.mark.asyncio
async def test_auto_discover_lan_with_no_radios_found_points_at_usb(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """MOR-4436: the empty-LAN message must mention the USB path too."""
    monkeypatch.setattr(
        "rigplane.discovery.discover_lan_radios", AsyncMock(return_value=[])
    )
    with pytest.raises(SystemExit) as excinfo:
        await cli._auto_discover_lan(timeout=0.1)
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "no radios found on LAN" in err
    assert "--serial-port" in err
    assert "--backend serial" in err


# ---------------------------------------------------------------------------
# Through main(): `rigplane --model <model> status` with no host, no port
# ---------------------------------------------------------------------------


def _usb_scan(
    monkeypatch: pytest.MonkeyPatch,
    found: list[RadioDiscoveryResult],
) -> None:
    async def _no_lan(*_a: object, **_k: object) -> list[object]:
        pytest.fail("a profile without LAN must not scan the network")

    monkeypatch.setattr(
        "rigplane.discovery.discover_serial_radios", AsyncMock(return_value=found)
    )
    monkeypatch.setattr("rigplane.discovery.discover_lan_radios", _no_lan)


@pytest.mark.parametrize(
    ("model", "protocol", "address"),
    [("IC-7300", "civ", 0x94), ("X6200", "civ", 0xA4)],
)
def test_main_status_without_host_or_port_uses_the_usb_scan(
    model: str,
    protocol: str,
    address: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _usb_scan(
        monkeypatch,
        [
            RadioDiscoveryResult(
                port="/dev/ttyUSB7",
                protocol=protocol,
                model=model,
                profile_id="x",
                baudrate=115200,
                address=address,
                description=model,
            )
        ],
    )
    run = run_main(["--model", model, "status"], monkeypatch, capsys)
    assert run.exit_code == 0, run.stderr
    (config,) = run.configs
    assert isinstance(config, SerialBackendConfig)
    assert config.device == "/dev/ttyUSB7"
    assert f"{FREQ_HZ:,} Hz" in run.stdout


def test_main_status_without_host_or_port_and_no_radio_exits_with_a_clear_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _usb_scan(monkeypatch, [])
    run = run_main(["--model", "IC-7300", "status"], monkeypatch, capsys)
    assert run.exit_code == 1
    assert run.configs == []
    assert "no radios found on serial ports" in run.stderr
    assert "--serial-port" in run.stderr


@pytest.mark.parametrize(
    ("args", "selected"),
    [
        (["--model", "IC-7300"], True),
        (["--model", "FTX-1"], True),
        (["--backend", "serial", "--radio-addr", "0x94"], False),
        (["--backend", "yaesu-cat"], False),
    ],
)
@pytest.mark.parametrize("count", [1, 2])
def test_main_serial_scan_output_respects_model_selection(
    args: list[str],
    selected: bool,
    count: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    found = [
        RadioDiscoveryResult(
            port=f"/dev/ttyUSB{i}",
            protocol="civ",
            model=model,
            profile_id="x",
            baudrate=baud,
            address=0x94,
            description="USB radio",
        )
        for i, (model, baud) in enumerate(
            [("INFERRED-ONE", 115200), ("INFERRED-TWO", 38400)], 1
        )
    ][:count]
    _usb_scan(monkeypatch, found)
    run = run_main([*args, "status"], monkeypatch, capsys)
    assert run.exit_code == (0 if count == 1 else 1), run.stderr
    scan_lines = run.stdout.splitlines()
    if count == 1:
        expected = "radio" if selected else "INFERRED-ONE"
        assert f"  Found {expected} on /dev/ttyUSB1 (115200 baud)" in scan_lines
    else:
        assert "  Found 2 radios — please specify one with --serial-port:" in scan_lines
        for i, radio in enumerate(found, 1):
            name = "" if selected else f"{radio.model} on "
            assert f"    {i}. {name}{radio.port} ({radio.baudrate} baud)" in scan_lines
    if selected:
        assert all(radio.model not in run.stdout for radio in found)

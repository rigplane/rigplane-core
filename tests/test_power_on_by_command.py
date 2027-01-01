"""MOR-5021: the ``[power].power_on_by_command`` profile capability.

Every shipped profile declares, per control transport, whether a power-on
command turns the radio back on: ``from_standby`` (only while the radio stays
powered and its USB serial port or LAN server stays up) or ``unsupported``.
``GET /api/v1/capabilities`` publishes the value for the active connection's
transport as ``powerOnByCommand`` and both as ``powerOnByCommandByTransport``.
The loader keeps a closed key and value set and makes each value agree with
the profile's other power-on facts.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from rigplane.core.radio_transport import RadioTransport
from rigplane.core.state_acquisition_policy import FieldAvailability
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.profiles import PowerOnByCommandByTransport, resolve_radio_profile
from rigplane.profiles.rig_loader import (
    VALID_POWER_ON_BY_COMMAND,
    RigLoadError,
    discover_rigs,
    load_rig,
)
from rigplane.web.server import WebServer

from test_web_capability_guards import _FakeWriter, _make_radio, _parse_json_body

_RIGS_DIR = Path(__file__).parents[1] / "rigs"

_U = "unsupported"
_S = "from_standby"

#: (serial, lan) per shipped profile.
_EXPECTED: dict[str, tuple[str, str]] = {
    "IC-705": (_U, _U),
    "IC-7610": (_S, _S),
    "IC-905": (_S, _S),
    "IC-9700": (_S, _S),
    "IC-7300": (_U, _U),
    "IC-7300MK2": (_U, _U),
    "FTX-1": (_U, _U),
    "FT-991A": (_U, _U),
    "G7250": (_U, _U),
    "IC-7110": (_U, _U),
    "TX-500": (_U, _U),
    "X6100": (_U, _U),
    "X6200": (_U, _U),
}


def _shipped_profile_files() -> list[Path]:
    return sorted(p for p in _RIGS_DIR.glob("*.toml") if not p.name.startswith("_"))


def test_value_set_is_closed() -> None:
    assert VALID_POWER_ON_BY_COMMAND == {"from_standby", "unsupported"}


@pytest.mark.parametrize("model, expected", sorted(_EXPECTED.items()))
def test_shipped_profile_values_per_transport(
    model: str, expected: tuple[str, str]
) -> None:
    value = resolve_radio_profile(model=model).power_on_by_command
    assert (value.serial, value.lan) == expected


def test_every_shipped_profile_is_covered_and_declares_it_explicitly() -> None:
    """A new profile cannot fall back to the default without a decision."""
    models = {cfg.model for cfg in discover_rigs(_RIGS_DIR).values()}
    assert models == set(_EXPECTED)
    for path in _shipped_profile_files():
        assert "power_on_by_command = {" in path.read_text(), path.name


@pytest.mark.parametrize("model", sorted(_EXPECTED))
def test_from_standby_agrees_with_power_on_facts(model: str) -> None:
    """``from_standby`` needs the command behind it; a radio that marks
    ``global.tx_state.power_on`` unsupported claims nothing, and a radio
    without LAN claims nothing over LAN."""
    profile = resolve_radio_profile(model=model)
    value = profile.power_on_by_command
    claims = _S in (value.serial, value.lan)
    acquisition = profile.state_acquisition
    if acquisition is not None:
        availability = acquisition.capability_for(
            FieldPath.global_("tx_state", "power_on")
        ).availability
        if availability is FieldAvailability.UNSUPPORTED:
            assert not claims
    if claims:
        assert profile.supports_capability("power_control")
        assert profile.supports_command("power_on")
    if not profile.has_lan:
        assert value.lan == _U


def test_power_on_command_alone_does_not_mean_power_on_works() -> None:
    """The IC-7300 binds 18 01 but cannot be brought back over USB."""
    profile = resolve_radio_profile(model="IC-7300")
    assert profile.supports_command("power_on")
    assert profile.power_on_by_command.serial == _U


def test_for_transport_and_default() -> None:
    value = PowerOnByCommandByTransport(serial="from_standby", lan="unsupported")
    assert value.for_transport(RadioTransport.SERIAL) == "from_standby"
    assert value.for_transport(RadioTransport.LAN) == "unsupported"
    assert value.for_transport(RadioTransport.REMOTE) == "unsupported"
    assert value.for_transport(RadioTransport.UNKNOWN) == "unsupported"
    assert PowerOnByCommandByTransport() == PowerOnByCommandByTransport(_U, _U)


# ── Loader validation ──────────────────────────────────────────────


def _variant(tmp_path: Path, rig: str, old: str, new: str) -> Path:
    for shared in _RIGS_DIR.glob("_*.toml"):
        shutil.copy(shared, tmp_path / shared.name)
    text = (_RIGS_DIR / f"{rig}.toml").read_text()
    assert text.count(old) == 1, (rig, old)
    path = tmp_path / f"{rig}.toml"
    path.write_text(text.replace(old, new))
    return path


_IC9700_LINE = 'power_on_by_command = { serial = "from_standby", lan = "from_standby" }'


@pytest.mark.parametrize(
    "new, match",
    [
        ('power_on_by_command = { serial = "maybe" }', r"\.serial must be one of"),
        ('power_on_by_command = { lan = "wake_preamble" }', r"\.lan must be one of"),
        ('power_on_by_command = { serial = "supported" }', "must be one of"),
        ("power_on_by_command = { serial = true }", "must be one of"),
        ('power_on_by_command = { usb = "from_standby" }', "unknown key 'usb'"),
        ('power_on_by_command = "from_standby"', "must be a table keyed by transport"),
    ],
)
def test_unknown_key_or_value_is_a_load_error(
    tmp_path: Path, new: str, match: str
) -> None:
    path = _variant(tmp_path, "ic9700", _IC9700_LINE, new)
    with pytest.raises(RigLoadError, match=match):
        load_rig(path)


def test_left_out_transport_and_key_default_to_unsupported(tmp_path: Path) -> None:
    path = _variant(
        tmp_path,
        "ic9700",
        _IC9700_LINE,
        'power_on_by_command = { lan = "from_standby" }',
    )
    assert load_rig(path).power_on_by_command == PowerOnByCommandByTransport(_U, _S)
    path = _variant(tmp_path, "ic9700", _IC9700_LINE, "")
    assert load_rig(path).power_on_by_command == PowerOnByCommandByTransport()


def test_lan_claim_without_lan_is_a_load_error(tmp_path: Path) -> None:
    path = _variant(
        tmp_path,
        "ic7300",
        'power_on_by_command = { serial = "unsupported" }',
        'power_on_by_command = { lan = "from_standby" }',
    )
    with pytest.raises(
        RigLoadError, match=r"\.lan = 'from_standby' requires \[radio\]"
    ):
        load_rig(path)


def test_claim_without_power_control_is_a_load_error(tmp_path: Path) -> None:
    path = _variant(
        tmp_path,
        "ftx1",
        'power_on_by_command = { serial = "unsupported" }',
        'power_on_by_command = { serial = "from_standby" }',
    )
    with pytest.raises(RigLoadError, match="requires the power_control capability"):
        load_rig(path)


def test_claim_without_power_on_command_is_a_load_error(tmp_path: Path) -> None:
    """X6200 declares ``power_control`` for the RF-power level only."""
    path = _variant(
        tmp_path,
        "x6200",
        'power_on_by_command = { serial = "unsupported" }',
        'power_on_by_command = { serial = "from_standby" }',
    )
    with pytest.raises(RigLoadError, match="requires a writable power_on command"):
        load_rig(path)


def test_claim_against_unsupported_power_on_state_is_a_load_error(
    tmp_path: Path,
) -> None:
    path = _variant(
        tmp_path,
        "ic9700",
        "[state_acquisition.capabilities]\n",
        '[state_acquisition.capabilities]\nunsupported = ["global.tx_state.power_on"]\n',
    )
    with pytest.raises(RigLoadError, match=r"\.serial = 'from_standby' contradicts"):
        load_rig(path)


# ── GET /api/v1/capabilities ───────────────────────────────────────


async def _capabilities(model: str, backend_id: str | None) -> dict:
    radio = _make_radio(model)
    if backend_id is not None:
        radio.backend_id = backend_id
    srv = WebServer(radio)
    writer = _FakeWriter()
    await srv._serve_capabilities(writer)  # noqa: SLF001
    return _parse_json_body(writer)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model, backend_id, expected",
    [
        ("IC-9700", "rigplane", _S),  # LAN backend
        ("IC-9700", "icom_serial", _S),  # USB serial backend
        ("IC-705", "icom_serial", _U),
        ("IC-705", "rigplane", _U),
        ("IC-7300", "icom_serial", _U),
        ("FTX-1", "yaesu_cat", _U),
        ("IC-9700", "rigctld", _U),  # no entry for a remote backend
        ("IC-9700", None, _U),  # unknown backend
    ],
)
async def test_capabilities_report_the_active_transport_value(
    model: str, backend_id: str | None, expected: str
) -> None:
    data = await _capabilities(model, backend_id)
    assert data["powerOnByCommand"] == expected
    serial, lan = _EXPECTED[model]
    assert data["powerOnByCommandByTransport"] == {"serial": serial, "lan": lan}
    assert data["powerOnCommand"] is resolve_radio_profile(
        model=model
    ).supports_command("power_on")


def test_api_docs_tell_receivers_to_treat_unknown_values_as_unsupported() -> None:
    docs = (Path(__file__).parents[1] / "docs" / "api" / "web.md").read_text()
    row = next(
        line for line in docs.splitlines() if line.startswith("| `powerOnByCommand` |")
    )
    assert "a value it does not know as `unsupported`" in row
    assert "`powerOnCommand`" in row
    assert "Power OFF Setting (for Remote Control)" in row
    assert "| `powerOnByCommandByTransport` |" in docs

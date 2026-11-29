"""MOR-5021: the ``[power].power_on_by_command`` profile capability.

Every shipped profile declares how a client can turn the radio on by
command; the value is published as ``powerOnByCommand`` in
``GET /api/v1/capabilities``. The loader keeps a closed value set and makes
the value agree with the profile's other power-on facts (``power_control``,
a writable power-on command, ``global.tx_state.power_on`` availability).
``wake_preamble`` is backed by the shared serial CI-V mechanism: the FE run
sized by ``icom_civ_wake_preamble_fe_count`` ahead of the power-on frame.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from rigplane.backends import factory
from rigplane.backends._icom_serial_base import _IcomSerialRadioBase
from rigplane.profiles import RadioProfile, resolve_radio_profile
from rigplane.profiles.rig_loader import (
    VALID_POWER_ON_BY_COMMAND,
    RigLoadError,
    discover_rigs,
    load_rig,
)
from rigplane.web.server import WebServer

from test_web_capability_guards import _FakeWriter, _make_radio, _parse_json_body

_RIGS_DIR = Path(__file__).parents[1] / "rigs"

_EXPECTED = {
    "IC-705": "wake_preamble",
    "IC-7300": "wake_preamble",
    "IC-7300MK2": "wake_preamble",
    "IC-7610": "wake_preamble",
    "IC-905": "wake_preamble",
    "IC-9700": "wake_preamble",
    "FTX-1": "unsupported",
    "FT-991A": "unsupported",
    "G7250": "unsupported",
    "TX-500": "unsupported",
    "X6100": "unsupported",
    "X6200": "unsupported",
}


def _shipped_profile_files() -> list[Path]:
    return sorted(p for p in _RIGS_DIR.glob("*.toml") if not p.name.startswith("_"))


def test_value_set_is_closed() -> None:
    assert VALID_POWER_ON_BY_COMMAND == {"supported", "wake_preamble", "unsupported"}


@pytest.mark.parametrize("model, expected", sorted(_EXPECTED.items()))
def test_shipped_profile_value(model: str, expected: str) -> None:
    assert resolve_radio_profile(model=model).power_on_by_command == expected


def test_every_shipped_profile_is_covered_and_declares_it_explicitly() -> None:
    """A new profile cannot fall back to the default without a decision."""
    models = {cfg.model for cfg in discover_rigs(_RIGS_DIR).values()}
    assert models == set(_EXPECTED)
    for path in _shipped_profile_files():
        assert "power_on_by_command = " in path.read_text(), path.name


@pytest.mark.parametrize("model", sorted(_EXPECTED))
def test_value_agrees_with_power_on_facts(model: str) -> None:
    """A profile that claims power-on binds the command behind it, and one
    that marks ``global.tx_state.power_on`` unsupported claims nothing."""
    profile = resolve_radio_profile(model=model)
    claims = profile.power_on_by_command != "unsupported"
    acquisition = profile.state_acquisition
    if acquisition is not None:
        from rigplane.core.state_acquisition_policy import FieldAvailability
        from rigplane.core.state_pipeline_contracts import FieldPath

        availability = acquisition.capability_for(
            FieldPath.global_("tx_state", "power_on")
        ).availability
        if availability is FieldAvailability.UNSUPPORTED:
            assert not claims
    if claims:
        assert profile.supports_capability("power_control")
        assert profile.supports_command("power_on")


@pytest.mark.parametrize(
    "model", sorted(m for m, v in _EXPECTED.items() if v == "wake_preamble")
)
def test_wake_preamble_profiles_route_to_the_serial_wake_mechanism(model: str) -> None:
    """``wake_preamble`` is what the serial backend does: every such model
    dispatches to an ``_IcomSerialRadioBase`` subclass, whose
    ``set_powerstat`` sends the FE run ahead of the power-on frame."""
    backend = factory._SERIAL_MODEL_CLASSES[model]()  # noqa: SLF001
    assert issubclass(backend, _IcomSerialRadioBase)
    assert "set_powerstat" in _IcomSerialRadioBase.__dict__


def test_profile_default_is_unsupported() -> None:
    field = RadioProfile.__dataclass_fields__["power_on_by_command"]
    assert field.default == "unsupported"


# ── Loader validation ──────────────────────────────────────────────


def _variant(tmp_path: Path, rig: str, old: str, new: str) -> Path:
    for shared in _RIGS_DIR.glob("_*.toml"):
        shutil.copy(shared, tmp_path / shared.name)
    text = (_RIGS_DIR / f"{rig}.toml").read_text()
    assert text.count(old) == 1, (rig, old)
    path = tmp_path / f"{rig}.toml"
    path.write_text(text.replace(old, new))
    return path


_IC7300_LINE = 'power_on_by_command = "wake_preamble"'


def test_unknown_value_is_a_load_error(tmp_path: Path) -> None:
    path = _variant(tmp_path, "ic7300", _IC7300_LINE, 'power_on_by_command = "maybe"')
    with pytest.raises(
        RigLoadError, match=r"\[power\]\.power_on_by_command must be one of"
    ):
        load_rig(path)


def test_non_string_value_is_a_load_error(tmp_path: Path) -> None:
    path = _variant(tmp_path, "ic7300", _IC7300_LINE, "power_on_by_command = true")
    with pytest.raises(RigLoadError, match="power_on_by_command must be one of"):
        load_rig(path)


def test_absent_key_defaults_to_unsupported(tmp_path: Path) -> None:
    path = _variant(tmp_path, "ic7300", _IC7300_LINE, "")
    assert load_rig(path).power_on_by_command == "unsupported"


def test_claim_without_power_control_is_a_load_error(tmp_path: Path) -> None:
    path = _variant(
        tmp_path,
        "ftx1",
        'power_on_by_command = "unsupported"',
        'power_on_by_command = "supported"',
    )
    with pytest.raises(RigLoadError, match="requires the power_control capability"):
        load_rig(path)


def test_claim_without_power_on_command_is_a_load_error(tmp_path: Path) -> None:
    """X6200 declares ``power_control`` for the RF-power level only."""
    path = _variant(
        tmp_path,
        "x6200",
        'power_on_by_command = "unsupported"',
        'power_on_by_command = "wake_preamble"',
    )
    with pytest.raises(RigLoadError, match="requires a writable power_on command"):
        load_rig(path)


def test_claim_against_unsupported_power_on_state_is_a_load_error(
    tmp_path: Path,
) -> None:
    path = _variant(
        tmp_path,
        "ic7300",
        "[state_acquisition.capabilities]\n",
        '[state_acquisition.capabilities]\nunsupported = ["global.tx_state.power_on"]\n',
    )
    with pytest.raises(RigLoadError, match="contradicts"):
        load_rig(path)


# ── GET /api/v1/capabilities ───────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model", ["IC-705", "IC-7300", "IC-9700", "FTX-1", "X6200", "FT-991A"]
)
async def test_capabilities_publish_power_on_by_command(model: str) -> None:
    srv = WebServer(_make_radio(model))
    writer = _FakeWriter()

    await srv._serve_capabilities(writer)  # noqa: SLF001

    data = _parse_json_body(writer)
    assert data["powerOnByCommand"] == _EXPECTED[model]

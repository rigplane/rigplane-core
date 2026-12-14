"""Per-transport write facts travel from profiles to the capability document."""

from pathlib import Path

import pytest

from rigplane.core.radio_transport import RadioTransport
from rigplane.profiles import get_radio_profile
from rigplane.profiles.rig_loader import RigLoadError, load_rig
from rigplane.web.server import WebServer
from test_mor4437_transport_capabilities import _MINIMAL_TOML
from test_web_capability_guards import _FakeWriter, _make_radio, _parse_json_body


def _load(tmp_path: Path, extra: str):
    path = tmp_path / "synthetic.toml"
    path.write_text(_MINIMAL_TOML + extra)
    return load_rig(path).to_profile()


def test_synthetic_transports_and_missing_data(tmp_path: Path) -> None:
    profile = _load(
        tmp_path,
        '\nset_mode = [0x06]\n'
        '[capabilities.transport_gaps.not_applied.lan]\n'
        'set_freq = "LAN reason"\n'
        '[capabilities.transport_gaps.not_applied.serial]\n'
        'set_mode = "Serial reason"\n',
    )
    gaps = profile.transport_capability_gaps
    assert gaps.unapplied_writes_for_transport(RadioTransport.LAN) == {
        "set_freq": "LAN reason"
    }
    assert gaps.unapplied_writes_for_transport(RadioTransport.SERIAL) == {
        "set_mode": "Serial reason"
    }
    assert gaps.unapplied_writes_for_transport(RadioTransport.REMOTE) == {}
    assert gaps.unapplied_writes_for_transport(RadioTransport.UNKNOWN) == {}
    assert _load(tmp_path, "").transport_capability_gaps.not_applied == {}
    assert get_radio_profile("icom_ic7300").transport_capability_gaps.not_applied == {}


@pytest.mark.parametrize(
    "extra",
    [
        '[capabilities.transport_gaps.not_applied.lan]\nset_typo = "reason"\n',
        '[capabilities.transport_gaps.not_applied.lan]\nget_freq = "reason"\n',
        '[capabilities.transport_gaps.not_applied.lan]\nset_freq = "   "\n',
        '[capabilities.transport_gaps.not_applied.lan]\nset_freq = 7\n',
        '[capabilities.transport_gaps.not_applied.usb]\nset_freq = "reason"\n',
        '[capabilities.transport_gaps.not_applied]\nlan = "reason"\n',
    ],
)
def test_invalid_entries_rejected(tmp_path: Path, extra: str) -> None:
    with pytest.raises(RigLoadError, match="transport_gaps.not_applied"):
        _load(tmp_path, "\n" + extra)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend_id", "expected"),
    [
        ("rigplane", {"set_nr_level", "set_nb_level", "set_key_speed",
                      "set_cw_pitch", "set_agc", "set_scope_mode"}),
        ("icom_serial", {"set_cw_pitch"}),
        ("rigctld", set()),
        ("unknown", set()),
    ],
)
async def test_g7250_capabilities_project_active_transport(backend_id, expected) -> None:
    radio = _make_radio("G7250")
    radio.backend_id = backend_id
    server = WebServer(radio)
    writer = _FakeWriter()
    await server._serve_capabilities(writer)  # noqa: SLF001
    payload = _parse_json_body(writer)
    entries = payload.get("unappliedWrites", {})
    assert set(entries) == expected
    assert all(isinstance(reason, str) and reason.strip() for reason in entries.values())
    if not expected:
        assert "unappliedWrites" not in payload


def test_g7250_data_keeps_split_read_and_agc_write_domain() -> None:
    profile = get_radio_profile("xiegu_g7250")
    assert profile.supports_command("get_split")
    assert profile.agc_modes == (0, 1, 3)
    assert profile.agc_readback_modes == (0, 1, 2, 3)

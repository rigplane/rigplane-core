"""Per-transport write facts travel from profiles to the capability document."""

from pathlib import Path
from typing import cast

import pytest
from test_mor4437_transport_capabilities import (
    _MINIMAL_TOML,
    TestCapabilitiesEndpointTransportGate as _CapabilitiesEndpoint,
)

from rigplane.backends.ic705.serial import XieguSerialRadio
from rigplane.backends.ic7300.serial import Ic7300SerialRadio
from rigplane.core.radio_transport import RadioTransport
from rigplane.profiles import get_radio_profile
from rigplane.profiles.rig_loader import RigLoadError, load_rig
from rigplane.radio import IcomRadio
from rigplane.web.api_contract import UnappliedWritesCapability


def _load(tmp_path: Path, extra: str):
    path = tmp_path / "synthetic.toml"
    path.write_text(_MINIMAL_TOML + extra)
    return load_rig(path).to_profile()


def test_synthetic_transports_and_missing_data(tmp_path: Path) -> None:
    profile = _load(
        tmp_path,
        "\nset_mode = [0x06]\n"
        "[capabilities.transport_gaps.not_applied.lan]\n"
        'set_freq = "LAN reason"\n'
        "[capabilities.transport_gaps.not_applied.serial]\n"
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
        "[capabilities.transport_gaps.not_applied.lan]\nset_freq = 7\n",
        '[capabilities.transport_gaps.not_applied.usb]\nset_freq = "reason"\n',
        '[capabilities.transport_gaps.not_applied]\nlan = "reason"\n',
    ],
)
def test_invalid_entries_rejected(tmp_path: Path, extra: str) -> None:
    with pytest.raises(RigLoadError, match="transport_gaps.not_applied"):
        _load(tmp_path, "\n" + extra)


@pytest.mark.asyncio
async def test_g7250_capabilities_project_active_transport() -> None:
    served = _CapabilitiesEndpoint._served_capabilities
    lan = await served(IcomRadio(host="192.0.2.1", model="G7250"))
    serial = await served(XieguSerialRadio(device="/dev/null", model="G7250"))
    unaffected = await served(Ic7300SerialRadio(device="/dev/null", model="IC-7300"))

    acknowledged = "The radio acknowledges this write but does not apply it over LAN."
    expected_lan: UnappliedWritesCapability = {
        "unappliedWrites": {
            "set_nr_level": acknowledged,
            "set_nb_level": acknowledged,
            "set_key_speed": acknowledged,
            "set_cw_pitch": acknowledged,
            "set_agc": "The radio does not apply AGC writes over LAN; readback is always raw 2.",
            "set_scope_mode": acknowledged,
        }
    }
    expected_serial: UnappliedWritesCapability = {
        "unappliedWrites": {
            "set_cw_pitch": "The radio does not apply CW pitch writes over USB."
        }
    }
    assert (
        cast(UnappliedWritesCapability, lan)["unappliedWrites"]
        == expected_lan["unappliedWrites"]
    )
    assert (
        cast(UnappliedWritesCapability, serial)["unappliedWrites"]
        == expected_serial["unappliedWrites"]
    )
    assert "unappliedWrites" not in cast(UnappliedWritesCapability, unaffected)
    for payload in (lan, serial):
        assert {"nr", "nb", "agc", "cw", "meters"} <= set(payload["capabilities"])
        assert {"nr_level", "nb_level", "key_speed", "cw_pitch"} <= set(
            payload["controls"]
        )
    assert lan["scope"] is True
    assert serial["scope"] is False  # The separate serial scope gap still applies.

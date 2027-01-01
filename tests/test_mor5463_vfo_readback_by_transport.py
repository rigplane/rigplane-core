"""MOR-5463: CI-V 0x25/0x26 readback semantics are transport-scoped profile data.

Bench sweep MOR-5458 (2026-12-07, G7250 firmware V1.0.1): over LAN
25 00/01 address VFO A/B ("absolute", MOR-5291); over USB serial they
address the selected/unselected VFO. With the MOR-5291 code a USB user who
selected VFO B got the next tune written as 25 01 — the UNSELECTED VFO on
serial — retuning VFO A and failing the 03 readback. The profile declares
``[vfo].readback_by_transport`` and the ONE shared mechanism
(``callable_support._vfo_readback_for_transport`` /
``RadioProfile.vfo_readback_for_transport``) resolves it from the live
backend's transport — never from the model name or ``has_lan``.

MOR-4565 (bench G7250, firmware 2.0.1, 2026-12-25): over LAN ``25 00``
follows the VFO selected when the session connected, not VFO A, so the LAN
entry is ``"unlabeled"``: the table is now
``{ lan = "unlabeled", serial = "selected_unselected" }`` and the LAN link
polls only the selected readout.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from rigplane.backends.ic705.serial import XieguSerialRadio
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.radio_transport import RadioTransport
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.types import bcd_encode
from rigplane.profiles import get_radio_profile
from rigplane.profiles.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.radio import IcomRadio
from rigplane.runtime._state_queries import (
    acquisition_profile_for_transport,
    acquisition_query_resolver_for_profile,
)
from rigplane.runtime.callable_support import (
    _absolute_vfo_frequency_readback,
    _vfo_readback_for_transport,
)

from _g7250_absolute_profile import absolute_g7250
from test_g7250_local_api import _station

RIGS_DIR = Path(__file__).parents[1] / "rigs"
_CIV_ADDR = 0xA0

_ACTIVE = FieldPath.active("0", "freq_mode", "freq_hz")
_ACTIVE_MODE = FieldPath.active("0", "freq_mode", "mode")
_UNSELECTED_FREQ = FieldPath.unselected("0", "freq_mode", "freq_hz")
_UNSELECTED_MODE = FieldPath.unselected("0", "freq_mode", "mode")
_SLOT_A = FieldPath.vfo_slot("0", "A", "freq_mode", "freq_hz")
_SLOT_B = FieldPath.vfo_slot("0", "B", "freq_mode", "freq_hz")


# ── Profile data ──────────────────────────────────────────────────────


class TestReadbackByTransportProfileData:
    def test_g7250_declares_lan_unlabeled_serial_selected_unselected(self) -> None:
        profile = get_radio_profile("G7250")
        assert profile.vfo_readback == "none"
        assert profile.vfo_readback_for_transport(RadioTransport.LAN) == "unlabeled"
        assert (
            profile.vfo_readback_for_transport(RadioTransport.SERIAL)
            == "selected_unselected"
        )
        # Unidentified links keep the profile-level value, as before.
        assert profile.vfo_readback_for_transport(RadioTransport.REMOTE) == "none"
        assert profile.vfo_readback_for_transport(RadioTransport.UNKNOWN) == "none"

    def test_only_the_g7250_declares_an_override(self) -> None:
        for model, rig in sorted(discover_rigs(RIGS_DIR).items()):
            by_transport = rig.vfo_readback_by_transport
            if model == "G7250":
                assert by_transport.lan == "unlabeled"
                assert by_transport.serial == "selected_unselected"
            else:
                assert by_transport.serial is None, model
                assert by_transport.lan is None, model

    def test_other_selected_unselected_radio_is_unchanged(self) -> None:
        # IC-7300 declares no table: its base readback wins on every link.
        profile = get_radio_profile("IC-7300")
        for transport in RadioTransport:
            assert (
                profile.vfo_readback_for_transport(transport) == "selected_unselected"
            )
            assert _vfo_readback_for_transport(profile, transport) == (
                "selected_unselected"
            )
            assert not _absolute_vfo_frequency_readback(profile, transport)


# ── Loader validation ─────────────────────────────────────────────────

_MINIMAL_TOML = """\
[radio]
id = "icom_ic7300"
model = "IC-7300"
civ_addr = 0x94
receiver_count = 1
has_lan = true
has_wifi = false

[spectrum]
seq_max = 11
amp_max = 160
data_len_max = 475

[capabilities]
features = ["audio", "scope", "meters", "tx"]

[modes]
list = ["USB", "LSB", "CW"]

[filters]
list = ["FIL1", "FIL2"]

[vfo]
scheme = "ab"

[[freq_ranges.ranges]]
label = "HF"
start_hz = 30000
end_hz = 60000000

[commands]
get_freq = [0x03]
set_freq = [0x05]

[commands.overrides]
"""


def _write_rig(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "test.toml"
    p.write_text(textwrap.dedent(content))
    return p


def _with_readback_override(toml_text: str, line: str) -> str:
    return toml_text.replace('[vfo]\nscheme = "ab"', f'[vfo]\nscheme = "ab"\n{line}')


class TestReadbackByTransportLoader:
    def test_serial_override_parses(self, tmp_path: Path) -> None:
        rig = load_rig(
            _write_rig(
                tmp_path,
                _with_readback_override(
                    _MINIMAL_TOML,
                    'readback_by_transport = { serial = "selected_unselected" }',
                ),
            )
        )
        profile = rig.to_profile()
        assert (
            profile.vfo_readback_for_transport(RadioTransport.SERIAL)
            == "selected_unselected"
        )
        assert profile.vfo_readback_for_transport(RadioTransport.LAN) == "none"

    def test_unknown_transport_key_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="readback_by_transport"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_readback_override(
                        _MINIMAL_TOML,
                        'readback_by_transport = { wifi = "absolute" }',
                    ),
                )
            )

    def test_unknown_value_is_a_load_error(self, tmp_path: Path) -> None:
        # The same closed value set the base [vfo].readback accepts.
        with pytest.raises(RigLoadError, match="readback_by_transport"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_readback_override(
                        _MINIMAL_TOML,
                        'readback_by_transport = { serial = "relative" }',
                    ),
                )
            )

    def test_non_table_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="readback_by_transport"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_readback_override(
                        _MINIMAL_TOML, 'readback_by_transport = "serial"'
                    ),
                )
            )

    def test_lan_override_requires_has_lan(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="has_lan"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_readback_override(
                        _MINIMAL_TOML.replace("has_lan = true", "has_lan = false"),
                        'readback_by_transport = { lan = "absolute" }',
                    ),
                )
            )


# ── Query resolution (polling / connect-time read) ────────────────────


def test_g7250_slot_and_unselected_queries_follow_the_transport() -> None:
    profile = get_radio_profile("G7250")
    lan = acquisition_query_resolver_for_profile(profile, transport=RadioTransport.LAN)
    serial = acquisition_query_resolver_for_profile(
        profile, transport=RadioTransport.SERIAL
    )
    # LAN (MOR-4565: `unlabeled`): the selected readout is 03 / 04 and
    # nothing else is read — no A/B slot, no unselected pair.
    for path in (_SLOT_A, _SLOT_B, _UNSELECTED_FREQ, _UNSELECTED_MODE):
        assert lan(path) is None, path
    selected = lan(_ACTIVE)
    assert selected is not None
    assert (selected.command, selected.data) == (0x03, b"")
    lan_mode = lan(_ACTIVE_MODE)
    assert lan_mode is not None
    assert (lan_mode.command, lan_mode.data) == (0x04, b"")
    serial_mode = serial(_ACTIVE_MODE)
    assert serial_mode is not None
    assert (serial_mode.command, serial_mode.data) == (0x26, b"\x00")
    # Serial: no slot reads; selected is 25 00, unselected is 25 01/26 01.
    assert serial(_SLOT_A) is None
    assert serial(_SLOT_B) is None
    selected = serial(_ACTIVE)
    assert selected is not None
    assert (selected.command, selected.data) == (0x25, b"\x00")
    unselected = serial(_UNSELECTED_FREQ)
    assert unselected is not None
    assert (unselected.command, unselected.data) == (0x25, b"\x01")
    unselected_mode = serial(_UNSELECTED_MODE)
    assert unselected_mode is not None
    assert (unselected_mode.command, unselected_mode.data) == (0x26, b"\x01")


def test_absolute_slot_queries_follow_the_profile_that_declares_them() -> None:
    """MOR-4565: the absolute A/B read stays profile data on a synthetic link."""
    profile = absolute_g7250()
    for transport in (RadioTransport.LAN, RadioTransport.SERIAL, None):
        resolve = acquisition_query_resolver_for_profile(profile, transport=transport)
        for path, selector in ((_SLOT_A, 0), (_SLOT_B, 1)):
            query = resolve(path)
            assert query is not None, (transport, path)
            assert (query.command, query.data) == (0x25, bytes([selector]))
        # 03 is the selected readout there, and no unselected read goes out.
        current = resolve(_ACTIVE)
        assert current is not None
        assert current.command == 0x03
        assert resolve(_UNSELECTED_FREQ) is None
        assert resolve(_UNSELECTED_MODE) is None


def test_g7250_declares_only_the_vfo_leaves_its_link_can_read() -> None:
    """Each link polls (and the startup gate waits for) only its own leaves.

    LIVE G7250 2026-12-07 (MOR-5458): before this, a USB session waited the
    10 s optional-read deadline for A/B leaves no read could answer, and a
    LAN session for the unselected pair, and every poll cycle recorded the
    unresolvable reads as failed.

    MOR-4565: no link of the radio reads VFO A/B, so the slot leaves are no
    longer declared at all; the LAN link (`unlabeled`) drops the unselected pair
    that the serial link reads.
    """
    profile = get_radio_profile("G7250")
    raw = profile.state_acquisition
    assert raw is not None
    declared = set(raw.pollable_paths())
    slots = {FieldPath.vfo_slot("main", slot, "freq_mode", "freq_hz") for slot in "AB"}
    unselected = {
        FieldPath.unselected("main", "freq_mode", name) for name in ("freq_hz", "mode")
    }
    assert not slots & declared
    assert unselected <= declared

    lan = acquisition_profile_for_transport(profile, RadioTransport.LAN)
    serial = acquisition_profile_for_transport(profile, RadioTransport.SERIAL)
    assert lan is not None and serial is not None
    assert declared - set(lan.pollable_paths()) == unselected
    assert declared - set(serial.pollable_paths()) == set()
    for transport in (RadioTransport.UNKNOWN, RadioTransport.REMOTE, None):
        assert acquisition_profile_for_transport(profile, transport) is raw


@pytest.mark.parametrize("model", ["IC-7300", "IC-705", "X6200"])
def test_single_meaning_profiles_keep_their_whole_declaration(model: str) -> None:
    profile = get_radio_profile(model)
    for transport in (RadioTransport.SERIAL, RadioTransport.LAN):
        assert (
            acquisition_profile_for_transport(profile, transport)
            is profile.state_acquisition
        )


def test_ic7300_queries_are_unchanged_on_both_transports() -> None:
    profile = get_radio_profile("IC-7300")
    for transport in (RadioTransport.LAN, RadioTransport.SERIAL):
        resolve = acquisition_query_resolver_for_profile(profile, transport=transport)
        assert resolve(_SLOT_A) is None
        unselected = resolve(_UNSELECTED_FREQ)
        assert unselected is not None
        assert (unselected.command, unselected.data) == (0x25, b"\x01")


# ── Frame decoding on real backend objects ────────────────────────────


def _observations(radio, command: int, data: bytes):  # noqa: ANN001, ANN202
    frame = parse_civ_frame(
        build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, command, data=data)
    )
    return radio._civ_runtime._observations_from_frame(frame)


def test_g7250_lan_selector_replies_do_not_publish_state() -> None:
    radio = IcomRadio(host="192.0.2.1", model="G7250")
    for selector in (0, 1):
        assert (
            _observations(radio, 0x25, bytes([selector]) + bcd_encode(7_100_000)) == ()
        )
        assert _observations(radio, 0x26, bytes([selector, 1, 0, 2])) == ()


def test_absolute_25_answers_are_slots_on_a_profile_that_declares_it() -> None:
    """The absolute decode is profile data (MOR-4565: a synthetic link)."""
    radio = IcomRadio(host="192.0.2.1", model="G7250", profile=absolute_g7250())
    (observed,) = _observations(radio, 0x25, b"\x00" + bcd_encode(7_100_000))
    assert (observed.path, observed.value) == (_SLOT_A, 7_100_000)
    (observed,) = _observations(radio, 0x25, b"\x01" + bcd_encode(14_200_000))
    assert (observed.path, observed.value) == (_SLOT_B, 14_200_000)


def test_g7250_serial_25_answers_are_selected_and_unselected() -> None:
    radio = XieguSerialRadio(device="/dev/null", model="G7250")
    (observed,) = _observations(radio, 0x25, b"\x00" + bcd_encode(7_100_000))
    assert (observed.path, observed.value) == (_ACTIVE, 7_100_000)
    (observed,) = _observations(radio, 0x25, b"\x01" + bcd_encode(14_200_000))
    assert (observed.path, observed.value) == (_UNSELECTED_FREQ, 14_200_000)


def test_ic7300_serial_25_answers_stay_selected_and_unselected() -> None:
    from rigplane.backends.ic7300.serial import Ic7300SerialRadio

    radio = Ic7300SerialRadio(device="/dev/null", model="IC-7300")
    (observed,) = _observations(radio, 0x25, b"\x01" + bcd_encode(14_200_000))
    assert (observed.path, observed.value) == (_UNSELECTED_FREQ, 14_200_000)


# ── Write routing: the MOR-5463 regression ────────────────────────────


@pytest.mark.asyncio
async def test_g7250_serial_tune_after_selecting_b_writes_25_00(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """USB, VFO B selected: the tune writes 25 00 (the selected VFO).

    The MOR-5291 code remembered slot "B" from the select ACK and wrote
    25 01 — on serial the UNSELECTED VFO — retuning A and then failing
    with "VFO B took ... but the selected VFO reads ...".
    """
    async with _station(monkeypatch) as (_web, radio, fake, *_rest):
        await radio.set_vfo_slot("B")
        await radio.set_freq(14_234_000)
        writes = [
            bytes(frame.data)
            for frame in fake.commands
            if frame.command == 0x25 and len(frame.data) == 6
        ]
        assert writes == [b"\x00" + bcd_encode(14_234_000)]
        assert fake.frequency_hz == 14_234_000

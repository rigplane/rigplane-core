"""MOR-5172: the CI-V filter-width index encoding is per-transport profile data.

LIVE evidence (Xiegu G7250, firmware V1.0.1): the 1A 03 width answer carries
the SAME index byte-encoded differently per link — packed BCD over USB serial
(0x33 = 33 -> 2900 Hz at FIL1, LIVE 2026-11-09, MOR-4352) and plain binary
over LAN (0x21 = 33 -> 2900 Hz, LIVE LAN 2026-12-02). The shared segmented
width decoder therefore resolves the encoding through
``[filters].encoding_by_transport`` against the backend's actual transport
(``control_transport_of``) — never from the model name.

SET direction is deliberately untouched: no LAN width write was ever probed,
so the encoder keeps BCD on both transports until live evidence says
otherwise (see rigs/g7250.toml ``[filters]`` note).
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from rigplane.backends.ic705.serial import Ic705SerialRadio, XieguSerialRadio
from rigplane.backends.ic7300.serial import Ic7300SerialRadio
from rigplane.core.radio_transport import RadioTransport
from rigplane.profiles import get_radio_profile
from rigplane.profiles.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.radio import IcomRadio
from rigplane.types import CivFrame

from _helpers import observe_selected_receiver

RIGS_DIR = Path(__file__).parents[1] / "rigs"


# ── Profile data ──────────────────────────────────────────────────────


class TestEncodingByTransportProfileData:
    def test_g7250_declares_the_lan_binary_override(self) -> None:
        profile = get_radio_profile("G7250")
        assert profile.filter_width_encoding == "segmented_bcd_index"
        assert (
            profile.filter_width_encoding_for_transport(RadioTransport.LAN)
            == "segmented_binary_index"
        )
        # USB serial and every unidentified link keep the BCD default.
        assert (
            profile.filter_width_encoding_for_transport(RadioTransport.SERIAL)
            == "segmented_bcd_index"
        )
        assert (
            profile.filter_width_encoding_for_transport(RadioTransport.REMOTE)
            == "segmented_bcd_index"
        )
        assert (
            profile.filter_width_encoding_for_transport(RadioTransport.UNKNOWN)
            == "segmented_bcd_index"
        )

    def test_only_the_g7250_declares_an_override(self) -> None:
        # Every other shipped profile keeps its base encoding on every
        # transport — the unchanged-behaviour contract of MOR-5172.
        # discover_rigs (not a raw *.toml glob) is the profile census: it
        # skips shared tables like _ctcss_tables_v1.toml, which are not rig
        # profiles and cannot be load_rig'ed on their own.
        for model, rig in sorted(discover_rigs(RIGS_DIR).items()):
            by_transport = rig.filter_width_encoding_by_transport
            if model == "G7250":
                assert by_transport.lan == "segmented_binary_index"
                assert by_transport.serial is None
            else:
                assert by_transport.serial is None, model
                assert by_transport.lan is None, model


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


def _with_filter_override(toml_text: str, line: str) -> str:
    """Add *line* to the ``[filters]`` table of the minimal rig."""
    return toml_text.replace("[vfo]", f"{line}\n\n[vfo]")


class TestEncodingByTransportLoader:
    def test_serial_override_parses(self, tmp_path: Path) -> None:
        rig = load_rig(
            _write_rig(
                tmp_path,
                _with_filter_override(
                    _MINIMAL_TOML,
                    'encoding_by_transport = { serial = "segmented_binary_index" }',
                ),
            )
        )
        profile = rig.to_profile()
        assert (
            profile.filter_width_encoding_for_transport(RadioTransport.SERIAL)
            == "segmented_binary_index"
        )
        assert (
            profile.filter_width_encoding_for_transport(RadioTransport.LAN)
            == "segmented_bcd_index"
        )

    def test_unknown_transport_key_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="encoding_by_transport"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_filter_override(
                        _MINIMAL_TOML,
                        'encoding_by_transport = { wifi = "segmented_binary_index" }',
                    ),
                )
            )

    def test_non_table_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="encoding_by_transport"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_filter_override(
                        _MINIMAL_TOML, 'encoding_by_transport = "serial"'
                    ),
                )
            )

    def test_table_index_is_not_a_transport_override(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="encoding_by_transport"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_filter_override(
                        _MINIMAL_TOML,
                        'encoding_by_transport = { lan = "table_index" }',
                    ),
                )
            )

    def test_lan_override_requires_has_lan(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="has_lan"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_filter_override(
                        _MINIMAL_TOML.replace("has_lan = true", "has_lan = false"),
                        'encoding_by_transport = { lan = "segmented_binary_index" }',
                    ),
                )
            )


# ── Decode behaviour on real backend objects ──────────────────────────


def _connected(radio):  # noqa: ANN001, ANN202 — test-local wiring
    """Bypass the connect handshake; MAIN selected (MOR-3591 posture)."""
    radio._civ_runtime._check_connected = lambda: None
    radio._civ_runtime._connected = True
    observe_selected_receiver(radio, 0)
    return radio


async def _width_from_reply(radio, payload: bytes) -> int:  # noqa: ANN001
    """Answer the 1A 03 read with *payload* and return the decoded Hz."""

    async def fake_expect(civ: bytes, **_: object) -> CivFrame:
        return CivFrame(
            to_addr=0xE0,
            from_addr=radio._radio_addr,
            command=0x1A,
            sub=0x03,
            data=payload,
        )

    radio._send_civ_expect = fake_expect
    radio._radio_state.main.mode = "USB"
    return await radio.get_filter_width(receiver=0)


@pytest.mark.asyncio
async def test_g7250_lan_decodes_the_index_as_binary() -> None:
    """LIVE LAN 2026-12-02: raw byte 0x21 = index 33 -> 2900 Hz."""
    radio = _connected(IcomRadio(host="192.0.2.1", model="G7250"))
    assert await _width_from_reply(radio, b"\x21") == 2900


@pytest.mark.asyncio
async def test_g7250_usb_decodes_the_index_as_bcd() -> None:
    """LIVE USB 2026-11: packed BCD 0x33 = index 33 -> 2900 Hz."""
    radio = _connected(XieguSerialRadio(device="/dev/null", model="G7250"))
    assert await _width_from_reply(radio, b"\x33") == 2900


@pytest.mark.asyncio
async def test_ic7300_serial_is_unchanged() -> None:
    """IC-7300 (serial-only link) keeps BCD: 0x33 = index 33 -> 2900 Hz."""
    radio = _connected(Ic7300SerialRadio(device="/dev/null", model="IC-7300"))
    assert await _width_from_reply(radio, b"\x33") == 2900


@pytest.mark.asyncio
async def test_ic705_serial_is_unchanged() -> None:
    radio = _connected(Ic705SerialRadio(device="/dev/null"))
    assert await _width_from_reply(radio, b"\x33") == 2900


@pytest.mark.asyncio
async def test_ic705_lan_is_unchanged() -> None:
    """The IC-705 answers BCD on both of its links: 0x33 -> 2900 Hz."""
    radio = _connected(IcomRadio(host="192.0.2.1", model="IC-705"))
    assert await _width_from_reply(radio, b"\x33") == 2900


# ── The observed-frame path shares the decoder ────────────────────────


def _observed_width(radio, payload: bytes) -> int:  # noqa: ANN001
    radio._radio_state.main.mode = "USB"
    frame = CivFrame(
        to_addr=0xE0,
        from_addr=radio._radio_addr,
        command=0x1A,
        sub=0x03,
        data=payload,
    )
    return radio._civ_runtime._decode_filter_width(frame)


def test_g7250_observed_frame_lan_binary() -> None:
    radio = _connected(IcomRadio(host="192.0.2.1", model="G7250"))
    assert _observed_width(radio, b"\x21") == 2900


def test_g7250_observed_frame_usb_bcd() -> None:
    radio = _connected(XieguSerialRadio(device="/dev/null", model="G7250"))
    assert _observed_width(radio, b"\x33") == 2900


def test_ic7300_observed_frame_unchanged() -> None:
    radio = _connected(Ic7300SerialRadio(device="/dev/null", model="IC-7300"))
    assert _observed_width(radio, b"\x33") == 2900

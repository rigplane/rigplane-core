"""Experimental receive-only IC-7110 profile, chosen by name only (MOR-7003).

The IC-7110 has never been on the bench: its profile is data from the
maker's paper (Icom CI-V Reference Guide A7897-9EX), selectable by explicit
model name or id only — never from the CI-V address, never offered by
discovery, never used as a default, never lent probe commands from, and
never counted for ``preferred_serial_bauds``. It is receive only
(``[receive_only]``): Core sends only the exact bodies in ``allowed`` plus
the four stops, everything else refuses before a byte reaches the wire.

Every row goes through the production path (``CoreRadio`` / the CI-V
runtime over the house fake transport), not only the pure function.
Expected wire bytes are hand-written literals, never computed by the
function under test. Replies fed to ``MockTransport`` are wrapped with
:func:`_helpers.wrap_civ_in_udp`. Nothing here waits, so no virtual clock
is needed; pacing sleeps are pinned to zero in the fixture.
"""

from __future__ import annotations

import json
import pathlib
from dataclasses import replace
from types import SimpleNamespace

import pytest
from _helpers import wrap_civ_in_udp

from rigplane.cli import _build_parser, _models
from rigplane.commands import CONTROLLER_ADDR, parse_civ_frame
from rigplane.commands.command_spec import AbsentCommandSpec
from rigplane.core.radio_state import RadioState
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.state_store import StateStore
from rigplane.core.types import bcd_encode
from rigplane.probe.readlist import build_read_plan
from rigplane.profiles import (
    get_radio_profile,
    preferred_serial_bauds,
    resolve_radio_profile,
)
from rigplane.profiles.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.runtime._civ_rx import CivRuntime
from rigplane.runtime.radio import CoreRadio
from rigplane.runtime.radios import CIV_PROFILE_MAP
from rigplane.runtime.tx_interlock import TxInterlockRefusal
from rigplane_testkit.leaked_radio_guard import fake_connected
from test_radio import MockTransport

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
RIGS_DIR = REPO_ROOT / "rigs"

ADDR = 0xBA
_E0 = f"{CONTROLLER_ADDR:02X}"
_BA = f"{ADDR:02X}"


def _req(body_hex: str) -> bytes:
    """A hand-written CI-V request frame to the IC-7110 (FE FE BA E0 ... FD)."""
    return bytes.fromhex(f"FEFE{_BA}E0{body_hex}FD")


def _rep(body_hex: str) -> bytes:
    """A hand-written CI-V reply frame from the IC-7110 (FE FE E0 BA ... FD)."""
    return bytes.fromhex(f"FEFE{_E0}{_BA}{body_hex}FD")


# Every read [commands] declares, as hand-written request frames. The
# scope views always carry the 00 MAIN / 01 SUB selector on the wire, so
# the bare map bodies below are read identities only — never sent as-is.
READ_FRAMES = {
    "get_transceiver_id": _req("1900"),
    "get_freq": _req("03"),
    "get_mode": _req("04"),
    "get_selected_freq": _req("2500"),
    "get_unselected_freq": _req("2501"),
    "get_selected_mode": _req("2600"),
    "get_unselected_mode": _req("2601"),
    "get_main_sub_band": _req("07D2"),
    "get_dual_watch": _req("1659"),
    "get_s_meter_sql_status": _req("1501"),
    "get_s_meter": _req("1502"),
    "get_usb_audio_output": _req("1A050111"),
    "get_transceiver_status": _req("1C00"),
    "scope_on": _req("2710"),
    "scope_data_output": _req("2711"),
    "get_scope_main_sub": _req("2712"),
    "get_scope_single_dual": _req("2713"),
    "get_scope_mode": _req("2714"),
    "get_scope_span": _req("2715"),
    "get_scope_edge": _req("2716"),
}
# The four flag writes the shared panorama path sends (G p.20): panel and
# waveform output on/off. Every other scope write is refused.
SCOPE_WRITE_FRAMES = {
    "scope_panel_off": _req("271000"),
    "scope_panel_on": _req("271001"),
    "scope_output_off": _req("271100"),
    "scope_output_on": _req("271101"),
}
# A span write for preset 3 (25 000 Hz): 00 50 02 00 00 is its
# little-endian BCD. Admitted nowhere, refused before the wire.
SPAN_WRITE_FRAME = _req("2715000050020000")
PTT_OFF_FRAME = _req("1C0000")
# 07 D1 selects SUB (guide): documented, but deliberately undeclared, so
# Core never moves the operator's selection.
SUB_SELECT_FRAME = _req("07D1")

# 14.074 MHz, the BCD vector pinned by tests/test_commands.py.
_FREQ_14_074 = bcd_encode(14_074_000)
REPLY_FREQ = _rep("03" + _FREQ_14_074.hex().upper())
REPLY_25_01 = _rep("2501" + _FREQ_14_074.hex().upper())
# S-meter 0120: 0 is S0, 120 is S9, 241 is S9+60 dB (guide G p.6).
REPLY_S_METER = _rep("15020120")
REPLY_DCD_OPEN = _rep("150101")
REPLY_BAND_MAIN = _rep("07D200")
REPLY_BAND_SUB = _rep("07D201")

_MAIN_S_METER = FieldPath.receiver("0", "meters", "s_meter")
_SUB_S_METER = FieldPath.receiver("1", "meters", "s_meter")
_UNSELECTED_FREQ = FieldPath.unselected("0", "freq_mode", "freq_hz")
_ACTIVE = FieldPath.global_("slow_state", "active")


def _connected_radio() -> tuple[CoreRadio, MockTransport]:
    profile = get_radio_profile("IC-7110")
    radio = CoreRadio("127.0.0.1", profile=profile)
    radio._civ_min_interval = 0  # noqa: SLF001 — no pacing sleeps in tests
    transport = MockTransport()
    radio._civ_transport = transport  # type: ignore[assignment]
    fake_connected(radio)
    return radio, transport


def _decoder() -> tuple[CivRuntime, RadioState]:
    """The production observation decoder over the IC-7110 profile."""
    profile = get_radio_profile("IC-7110")
    radio_state = RadioState()
    host = SimpleNamespace(
        _profile=profile,
        _state_store=StateStore(),
        _radio_state=radio_state,
        _radio_addr=ADDR,
    )
    return CivRuntime(host), radio_state


def _load_with_shared(tmp_path: pathlib.Path, name: str, text: str):
    """Write a rig variant beside the shared catalogs its TOML refers to."""
    for shared in RIGS_DIR.glob("_*.toml"):
        (tmp_path / shared.name).write_bytes(shared.read_bytes())
    path = tmp_path / f"{name}.toml"
    path.write_text(text, encoding="utf-8")
    return load_rig(path)


class TestProfileLoads:
    def test_loads_as_experimental_receive_only(self) -> None:
        config = load_rig(RIGS_DIR / "ic7110.toml")
        assert config.model == "IC-7110"
        assert config.id == "icom_ic7110"
        assert config.civ_addr == ADDR
        assert config.receiver_count == 2
        assert config.has_lan is False
        assert config.has_wifi is True
        assert config.experimental is True
        profile = config.to_profile()
        assert "tx" not in profile.capabilities
        assert profile.receive_only is not None
        assert profile.experimental is True

    def test_hand_written_read_bodies_are_admitted_and_writes_listed(self) -> None:
        """The hand-written reads are admitted, and the admitted set holds
        exactly those plus the four flag writes and the six selector-form
        scope views (27 14/15/16 with the 00/01 receiver byte)."""
        profile = get_radio_profile("IC-7110")
        assert profile.receive_only_bodies is not None
        bodies = {frame[4:-1] for frame in READ_FRAMES.values()}
        assert bodies < profile.receive_only_bodies
        assert profile.receive_only_bodies - bodies == {
            bytes.fromhex(body)
            for body in (
                "271000",
                "271001",
                "271100",
                "271101",
                "271400",
                "271401",
                "271500",
                "271501",
                "271600",
                "271601",
            )
        }

    def test_usb_audio_output_read_is_hand_written_and_admitted(self) -> None:
        """The USB AF/IF read (G p.10) is a hand-written frame, admitted by
        the receive-only list and built from the profile's own bytes."""
        profile = get_radio_profile("IC-7110")
        assert profile.receive_only_bodies is not None
        assert READ_FRAMES["get_usb_audio_output"] == _req("1A050111")
        assert bytes(profile.command_map.get("get_usb_audio_output")) == bytes.fromhex(
            "1A050111"
        )
        assert READ_FRAMES["get_usb_audio_output"][4:-1] in profile.receive_only_bodies

    def test_every_declared_get_command_is_listed(self) -> None:
        profile = get_radio_profile("IC-7110")
        assert profile.command_map is not None
        assert profile.receive_only_bodies is not None
        for name in profile.command_map:
            if not name.startswith("get_"):
                continue
            assert bytes(profile.command_map.get(name)) in (
                profile.receive_only_bodies
            ), name

    def test_ptt_off_passes_through_the_stops_rule_not_the_list(self) -> None:
        """The release lives in the admission check, not in ``allowed``."""
        profile = get_radio_profile("IC-7110")
        assert profile.receive_only_bodies is not None
        assert bytes.fromhex("1C0000") not in profile.receive_only_bodies

    def test_span_write_body_is_admitted_nowhere(self) -> None:
        """No viewport write may leave: the span SET body is in neither
        the read set nor the admitted set."""
        profile = get_radio_profile("IC-7110")
        assert profile.receive_only_bodies is not None
        assert SPAN_WRITE_FRAME[4:-1] not in profile.receive_only_bodies

    def test_scope_span_presets_are_half_widths(self) -> None:
        """The 27 15 ladder (G p.33): ±half-widths, published doubled."""
        profile = get_radio_profile("IC-7110")
        assert profile.scope_span_presets_hz == (
            2500,
            5000,
            10000,
            25000,
            50000,
            100000,
            250000,
            500000,
        )
        assert profile.scope_span_preset_semantics == "half_width"
        assert profile.scope_span_view_widths_hz == tuple(
            2 * preset for preset in profile.scope_span_presets_hz
        )
        assert "scope" in profile.capabilities


class TestExplicitNameOnly:
    def test_address_alone_resolves_no_profile(self) -> None:
        assert 0xBA not in CIV_PROFILE_MAP
        with pytest.raises(ValueError, match="Cannot resolve a radio profile"):
            resolve_radio_profile(radio_addr=0xBA)

    def test_explicit_name_and_id_resolve(self) -> None:
        assert get_radio_profile("IC-7110").model == "IC-7110"
        assert get_radio_profile("icom_ic7110").model == "IC-7110"
        assert get_radio_profile("IC-7110").civ_addr == ADDR

    def test_preferred_serial_bauds_excludes_the_experimental_profile(
        self,
    ) -> None:
        rigs = discover_rigs(RIGS_DIR)
        assert rigs["IC-7110"].experimental is True
        expected = tuple(
            sorted(
                {
                    rig.default_baud
                    for rig in rigs.values()
                    if rig.protocol_type == "civ" and not rig.experimental
                },
                reverse=True,
            )
        )
        assert preferred_serial_bauds("civ") == expected

    def test_experimental_profile_lends_no_probe_commands(self) -> None:
        """IC-7110's reads never fill another profile's declared-absent gap."""
        base = load_rig(RIGS_DIR / "ic7300.toml")
        config = replace(
            base,
            commands={
                **base.commands,
                "get_dual_watch": AbsentCommandSpec("IC-7110 probe: borrow check"),
            },
        )
        ic7110 = load_rig(RIGS_DIR / "ic7110.toml")
        plan = build_read_plan(config, siblings=(ic7110,))
        assert "get_dual_watch" in {item.name for item in plan.skipped}
        assert "get_dual_watch" not in {item.name for item in plan.asked}

        ic9700 = load_rig(RIGS_DIR / "ic9700.toml")
        plan = build_read_plan(config, siblings=(ic9700, ic7110))
        (item,) = [item for item in plan.asked if item.name == "get_dual_watch"]
        assert item.body == bytes((0x16, 0x59))
        assert item.note == "bytes from profile(s): IC-9700"

    def test_same_rules_on_ic7300_copied_with_experimental_true(
        self, tmp_path: pathlib.Path
    ) -> None:
        text = (RIGS_DIR / "ic7300.toml").read_text(encoding="utf-8")
        text = text.replace(
            'model = "IC-7300"\n', 'model = "IC-7300X"\nexperimental = true\n', 1
        )
        copy = _load_with_shared(tmp_path, "ic7300", text)
        assert copy.experimental is True
        assert copy.to_profile().experimental is True

        base = load_rig(RIGS_DIR / "ic7300.toml")
        config = replace(
            base,
            commands={
                **base.commands,
                "get_dual_watch": AbsentCommandSpec("IC-7110 probe: borrow check"),
            },
        )
        plan = build_read_plan(config, siblings=(copy,))
        assert "get_dual_watch" in {item.name for item in plan.skipped}

    def test_experimental_must_be_a_boolean(self, tmp_path: pathlib.Path) -> None:
        for shared in RIGS_DIR.glob("_*.toml"):
            (tmp_path / shared.name).write_bytes(shared.read_bytes())
        text = (RIGS_DIR / "ic7110.toml").read_text(encoding="utf-8")
        path = tmp_path / "ic7110.toml"
        path.write_text(
            text.replace("experimental = true", "experimental = 1", 1),
            encoding="utf-8",
        )
        with pytest.raises(RigLoadError, match="must be a boolean"):
            load_rig(path)


class TestReceiveOnlySeats:
    async def test_set_ptt_true_refused_with_zero_bytes(self) -> None:
        radio, transport = _connected_radio()
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.set_ptt(True)
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    async def test_mode_write_refused_with_zero_bytes(self) -> None:
        radio, transport = _connected_radio()
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.send_civ(0x06, data=b"\x01")
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    async def test_sub_select_refused_with_zero_bytes(self) -> None:
        radio, transport = _connected_radio()
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._send_civ_raw(  # noqa: SLF001
                SUB_SELECT_FRAME, wait_response=False
            )
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    async def test_ptt_off_passes(self) -> None:
        radio, transport = _connected_radio()
        await radio.set_ptt(False)
        assert transport.sent_packets[-1].endswith(PTT_OFF_FRAME)

    async def test_admitted_reads_pass(self) -> None:
        radio, transport = _connected_radio()
        for name, frame in READ_FRAMES.items():
            assert (
                await radio._send_civ_raw(frame, wait_response=False)  # noqa: SLF001
                is None
            ), name
            assert transport.sent_packets[-1].endswith(frame), name

    async def test_admitted_scope_flag_writes_pass(self) -> None:
        radio, transport = _connected_radio()
        for name, frame in SCOPE_WRITE_FRAMES.items():
            assert (
                await radio._send_civ_raw(frame, wait_response=False)  # noqa: SLF001
                is None
            ), name
            assert transport.sent_packets[-1].endswith(frame), name

    async def test_span_write_refused_with_zero_bytes(self) -> None:
        radio, transport = _connected_radio()
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.set_scope_span(3)
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    async def test_scope_mode_write_refused_with_zero_bytes(self) -> None:
        radio, transport = _connected_radio()
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.set_scope_mode(1)
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    async def test_admitted_read_round_trip_through_wrapped_reply(self) -> None:
        radio, transport = _connected_radio()
        transport.queue_response(wrap_civ_in_udp(REPLY_FREQ))
        got = await radio._send_civ_raw(  # noqa: SLF001
            READ_FRAMES["get_freq"], wait_response=True
        )
        assert got == parse_civ_frame(REPLY_FREQ)


class TestReplyFiling:
    def test_band_report_files_the_selected_band(self) -> None:
        runtime, _ = _decoder()
        (main,) = runtime._observations_from_frame(  # noqa: SLF001
            parse_civ_frame(REPLY_BAND_MAIN)
        )
        assert (main.path, main.value) == (_ACTIVE, "MAIN")
        (sub,) = runtime._observations_from_frame(  # noqa: SLF001
            parse_civ_frame(REPLY_BAND_SUB)
        )
        assert (sub.path, sub.value) == (_ACTIVE, "SUB")

    @pytest.mark.parametrize("band", ["MAIN", "SUB"])
    def test_selected_vfo_reply_is_never_filed_under_sub(self, band: str) -> None:
        """25 01 is MAIN's other VFO whatever band the panel has selected."""
        runtime, radio_state = _decoder()
        d2 = REPLY_BAND_SUB if band == "SUB" else REPLY_BAND_MAIN
        runtime._handle_07(parse_civ_frame(d2), None, radio_state)  # noqa: SLF001
        assert radio_state.active == band
        (observed,) = runtime._observations_from_frame(  # noqa: SLF001
            parse_civ_frame(REPLY_25_01)
        )
        assert (observed.path, observed.value) == (
            _UNSELECTED_FREQ,
            14_074_000,
        )

    def test_dcd_files_under_main_after_d2_said_main(self) -> None:
        runtime, radio_state = _decoder()
        runtime._handle_07(  # noqa: SLF001
            parse_civ_frame(REPLY_BAND_MAIN), None, radio_state
        )
        (observed,) = runtime._observations_from_frame(  # noqa: SLF001
            parse_civ_frame(REPLY_DCD_OPEN)
        )
        assert (observed.path, observed.value) == (
            FieldPath.receiver("0", "operator_toggles", "dcd"),
            True,
        )

    def test_s_meter_files_under_main_after_d2_said_main(self) -> None:
        runtime, radio_state = _decoder()
        runtime._handle_07(  # noqa: SLF001
            parse_civ_frame(REPLY_BAND_MAIN), None, radio_state
        )
        (observed,) = runtime._observations_from_frame(  # noqa: SLF001
            parse_civ_frame(REPLY_S_METER)
        )
        assert (observed.path, observed.value) == (_MAIN_S_METER, 120)

    def test_s_meter_is_not_filed_under_main_after_d2_said_sub(self) -> None:
        runtime, radio_state = _decoder()
        runtime._handle_07(  # noqa: SLF001
            parse_civ_frame(REPLY_BAND_SUB), None, radio_state
        )
        (observed,) = runtime._observations_from_frame(  # noqa: SLF001
            parse_civ_frame(REPLY_S_METER)
        )
        assert (observed.path, observed.value) == (_SUB_S_METER, 120)
        assert observed.path != _MAIN_S_METER


class TestModelsMarksExperimental:
    def _entries(self, capsys) -> dict:
        args = _build_parser().parse_args(["models", "--json"])
        assert _models.run(args) == 0
        payload = json.loads(capsys.readouterr().out)
        return {entry["model"]: entry for entry in payload["models"]}

    def test_models_marks_ic7110_experimental(self, capsys) -> None:
        by_model = self._entries(capsys)
        entry = by_model["IC-7110"]
        assert entry["id"] == "icom_ic7110"
        assert entry["name"] == "Icom IC-7110 (experimental)"
        assert entry["experimental"] is True
        assert entry["protocol"] == "civ"
        assert entry["transports"] == ["USB CI-V"]
        assert entry["backends"] == ["serial"]
        assert entry["profile_only"] is False

    def test_models_text_marks_ic7110(self, capsys) -> None:
        args = _build_parser().parse_args(["models"])
        assert _models.run(args) == 0
        text = capsys.readouterr().out
        assert "Icom IC-7110 (experimental)" in text

    def test_models_leaves_other_lines_alone(self, capsys) -> None:
        by_model = self._entries(capsys)
        ic7300 = by_model["IC-7300"]
        assert ic7300["name"] == "Icom IC-7300"
        assert ic7300["experimental"] is False
        assert ic7300["transports"] == ["USB CI-V"]
        assert " (experimental)" not in ic7300["name"]

        rigs = discover_rigs(RIGS_DIR)
        assert set(by_model) == set(rigs.keys())
        assert sum(1 for e in by_model.values() if e["experimental"]) == 1


def test_no_discovery_result_leads_to_an_experimental_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mark holds for any radio: a scan that names the model, or a Xiegu
    model id read from the radio, does not select a marked profile."""
    import rigplane.profiles as profiles_module
    from rigplane.cli._probe import _config_for_result

    rigs = discover_rigs(RIGS_DIR)
    plain = next(config for config in rigs.values() if config.model == "G7250")
    found = SimpleNamespace(model="G7250", profile_id=plain.id)
    assert _config_for_result(rigs, found) is plain
    model_id = plain.to_profile().xiegu_model_id.to_bytes(2, "big")

    marked = replace(plain, experimental=True)
    rigs = {
        name: marked if config is plain else config for name, config in rigs.items()
    }
    assert _config_for_result(rigs, found) is None

    for config, expected in ((plain, "G7250"), (marked, None)):
        profile = config.to_profile()
        monkeypatch.setattr(
            profiles_module, "_ensure_loaded", lambda p=profile: {p.id: p}
        )
        match = profiles_module.profile_by_xiegu_model_id(model_id)
        assert (match.model if match else None) == expected

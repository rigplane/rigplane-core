"""Receive-only profiles (MOR-7002, part 1).

A radio profile can declare that the radio is used for receive only via
the optional top-level ``[receive_only]`` TOML table. For such a profile
Core sends only an exact, closed set of CI-V frames, whoever asks: the
declared body of a ``get_*`` command, an ``allowed_writes`` entry, or a
stop (PTT off, tuner off, voice memory stop, CW stop). Everything else is
refused with the existing ``TxInterlockRefusal`` (``reason_code``
``"receive_only"``) before a byte reaches the transport.

Every row goes through the production path (``CoreRadio`` / the CI-V
runtime over the house fake transports), not only the pure function.
Receive-only variants are derived from three shipped profiles (IC-705,
IC-9700, IC-7300) by loading their TOML with the table added and ``tx``
removed. Expected wire bytes are hand-written literals, never computed
by the function under test. Nothing here waits, so no virtual clock is
needed; pacing sleeps are pinned to zero in the fixture.
"""

from __future__ import annotations

import dataclasses
import pathlib

import pytest

from rigplane.commands import CONTROLLER_ADDR, parse_civ_frame
from rigplane.commands.command_map import CommandMap
from rigplane.core.exceptions import CommandError
from rigplane.profiles import RadioProfile, ReceiveOnlySpec
from rigplane.profiles.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.runtime.radio import CoreRadio
from rigplane.runtime.tx_interlock import TxInterlockRefusal, check_receive_only_frame
from rigplane_testkit.leaked_radio_guard import fake_connected
from test_radio import MockTransport

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
RIGS_DIR = REPO_ROOT / "rigs"

MODEL_FILES = {
    "IC-705": ("ic705.toml", 0xA4),
    "IC-9700": ("ic9700.toml", 0xA2),
    "IC-7300": ("ic7300.toml", 0x94),
}

# Modulation-source menu writes, one declared shape per profile.
MOD_WRITE_BODIES = {
    "IC-705": bytes.fromhex("1A05011610"),
    "IC-9700": bytes.fromhex("1A05011310"),
    "IC-7300": bytes.fromhex("1A05006510"),
}
MOD_READ_BODIES = {
    "IC-705": bytes.fromhex("1A050116"),
    "IC-9700": bytes.fromhex("1A050113"),
    "IC-7300": bytes.fromhex("1A050065"),
}

# Hand-written CI-V frames (FE FE <to> E0 <body> FD).
FRAMES: dict[str, dict[str, bytes]] = {}
for _model, (_stem, _addr) in MODEL_FILES.items():
    _a = f"{_addr:02X}"
    FRAMES[_model] = {
        "ptt_on": bytes.fromhex(f"FEFE{_a}E01C0001FD"),
        "ptt_off": bytes.fromhex(f"FEFE{_a}E01C0000FD"),
        "tuner_off": bytes.fromhex(f"FEFE{_a}E01C0100FD"),
        "tuner_start": bytes.fromhex(f"FEFE{_a}E01C0102FD"),
        "tuner_read": bytes.fromhex(f"FEFE{_a}E01C01FD"),
        "voice_stop": bytes.fromhex(f"FEFE{_a}E0280000FD"),
        "voice_start": bytes.fromhex(f"FEFE{_a}E0280001FD"),
        "cw_stop": bytes.fromhex(f"FEFE{_a}E017FFFD"),
        "cw_text_hi": bytes.fromhex(f"FEFE{_a}E0174849FD"),
        "vox_on": bytes.fromhex(f"FEFE{_a}E0164601FD"),
        "vox_read": bytes.fromhex(f"FEFE{_a}E01646FD"),
        "get_freq": bytes.fromhex(f"FEFE{_a}E003FD"),
        "get_freq_extra": bytes.fromhex(f"FEFE{_a}E00300FD"),
        "get_mode": bytes.fromhex(f"FEFE{_a}E004FD"),
        "mod_write": bytes.fromhex(f"FEFE{_a}E0") + MOD_WRITE_BODIES[_model] + b"\xfd",
        "mod_read": bytes.fromhex(f"FEFE{_a}E0") + MOD_READ_BODIES[_model] + b"\xfd",
        "dv_data": bytes.fromhex(f"FEFE{_a}E02200FD"),
        "scan_start": bytes.fromhex(f"FEFE{_a}E00E01FD"),
        "memory_write": bytes.fromhex(f"FEFE{_a}E0090001FD"),
        # 14.074 MHz, the BCD vector pinned by tests/test_commands.py.
        "freq_write": bytes.fromhex(f"FEFE{_a}E0050040071400FD"),
        "ptt_on_cmd29": bytes.fromhex(f"FEFE{_a}E029001C0001FD"),
        "read_cmd29": bytes.fromhex(f"FEFE{_a}E0290003FD"),
        "ptt_off_cmd29": bytes.fromhex(f"FEFE{_a}E029001C0000FD"),
        "tuner_off_cmd29": bytes.fromhex(f"FEFE{_a}E029011C0100FD"),
        "voice_stop_cmd29": bytes.fromhex(f"FEFE{_a}E02900280000FD"),
        "cw_stop_cmd29": bytes.fromhex(f"FEFE{_a}E0290117FFFD"),
        "allowed_write": bytes.fromhex(f"FEFE{_a}E0271001FD"),
        "allowed_write_extra": bytes.fromhex(f"FEFE{_a}E027100100FD"),
        "allowed_write_prefix": bytes.fromhex(f"FEFE{_a}E02710FD"),
        "embedded_fe": bytes.fromhex(f"FEFE{_a}E003FEFD"),
        "embedded_fd": bytes.fromhex(f"FEFE{_a}E003FDFD"),
        "embedded_fc": bytes.fromhex(f"FEFE{_a}E003FCFD"),
    }


def _write_rig(path: pathlib.Path, text: str) -> pathlib.Path:
    """Write a rig variant beside the shared catalogs its TOML refers to."""
    for shared in RIGS_DIR.glob("_*.toml"):
        (path.parent / shared.name).write_text(shared.read_text())
    path.write_text(text)
    return path


def _hex_body(body: bytes) -> str:
    return "[" + ", ".join(f"0x{byte:02X}" for byte in body) + "]"


def _receive_only_toml(model: str, *, allowed: tuple[bytes, ...] = ()) -> str:
    """The shipped TOML with ``tx`` removed and the table added."""
    filename, _ = MODEL_FILES[model]
    lines = (RIGS_DIR / filename).read_text().splitlines(keepends=True)
    kept = [line for line in lines if line.strip() not in ('"tx",', '"tx"')]
    assert len(kept) == len(lines) - 1, "fixture assumption: one tx line"
    bodies = ", ".join(_hex_body(body) for body in allowed)
    return "".join(kept) + f"\n[receive_only]\nallowed_writes = [{bodies}]\n"


def _load_receive_only_profile(
    tmp_path: pathlib.Path, model: str, *, allowed: tuple[bytes, ...] = ()
) -> RadioProfile:
    filename, _ = MODEL_FILES[model]
    stem = filename.removesuffix(".toml")
    path = _write_rig(
        tmp_path / f"{stem}-receive-only.toml",
        _receive_only_toml(model, allowed=allowed),
    )
    config = load_rig(path)
    assert "tx" not in config.capabilities
    profile = config.to_profile()
    assert profile.receive_only == ReceiveOnlySpec(allowed_writes=allowed)
    return profile


def _connected_radio(profile: RadioProfile) -> tuple[CoreRadio, MockTransport]:
    radio = CoreRadio("127.0.0.1", profile=profile)
    radio._civ_min_interval = 0  # noqa: SLF001 — no pacing sleeps in tests
    transport = MockTransport()
    radio._civ_transport = transport  # type: ignore[assignment]
    fake_connected(radio)
    return radio, transport


def _refusal_frames(model: str) -> dict[str, bytes]:
    """Every production-path refusal row for one profile (hand-written)."""
    frames = FRAMES[model]
    return {
        "ptt_on": frames["ptt_on"],
        "cw_text": frames["cw_text_hi"],
        "vox_on": frames["vox_on"],
        "tuner_start": frames["tuner_start"],
        "voice_start": frames["voice_start"],
        "mod_write": frames["mod_write"],
        "dv_data": frames["dv_data"],
        "scan_start": frames["scan_start"],
        "memory_write": frames["memory_write"],
        "freq_write": frames["freq_write"],
        "ptt_on_cmd29": frames["ptt_on_cmd29"],
        "read_cmd29": frames["read_cmd29"],
    }


class TestReceiveOnlyPureAdmission:
    """The pure rule, before any transport exists."""

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    def test_absent_table_passes_everything(self, model: str) -> None:
        profile = discover_rigs(RIGS_DIR)[model].to_profile()
        assert profile.receive_only is None
        _, addr = MODEL_FILES[model]
        for frame in _refusal_frames(model).values():
            assert check_receive_only_frame(profile, addr, frame) is None, frame.hex(
                " "
            )

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    def test_every_declared_read_passes(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(tmp_path, model)
        _, addr = MODEL_FILES[model]
        assert profile.command_map is not None
        get_names = [name for name in profile.command_map if name.startswith("get_")]
        assert get_names, "fixture assumption: the profile declares reads"
        for name in get_names:
            body = bytes(profile.command_map.get(name))
            frame = bytes((0xFE, 0xFE, addr, CONTROLLER_ADDR)) + body + b"\xfd"
            assert check_receive_only_frame(profile, addr, frame) is None, name

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    def test_stops_pass_bare_and_wrapped(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(tmp_path, model)
        _, addr = MODEL_FILES[model]
        frames = FRAMES[model]
        for key in (
            "ptt_off",
            "tuner_off",
            "voice_stop",
            "cw_stop",
            "ptt_off_cmd29",
            "tuner_off_cmd29",
            "voice_stop_cmd29",
            "cw_stop_cmd29",
        ):
            assert check_receive_only_frame(profile, addr, frames[key]) is None, key

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    def test_allowed_write_passes_only_byte_for_byte(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(
            tmp_path, model, allowed=(bytes.fromhex("271001"),)
        )
        _, addr = MODEL_FILES[model]
        frames = FRAMES[model]
        assert check_receive_only_frame(profile, addr, frames["allowed_write"]) is None
        for key in ("allowed_write_extra", "allowed_write_prefix", "ptt_on_cmd29"):
            with pytest.raises(TxInterlockRefusal) as excinfo:
                check_receive_only_frame(profile, addr, frames[key])
            assert excinfo.value.reason_code == "receive_only", key

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    def test_refusal_matrix(self, tmp_path: pathlib.Path, model: str) -> None:
        profile = _load_receive_only_profile(tmp_path, model)
        _, addr = MODEL_FILES[model]
        frames = FRAMES[model]
        rows = dict(_refusal_frames(model))
        rows["read_with_extra_byte"] = frames["get_freq_extra"]
        other_addr = next(a for m, (_, a) in MODEL_FILES.items() if m != model)
        rows["other_destination"] = (
            bytes((0xFE, 0xFE, other_addr, CONTROLLER_ADDR)) + b"\x1c\x00\x01\xfd"
        )
        rows["two_frames"] = frames["ptt_off"] + frames["ptt_off"]
        rows["embedded_fe"] = frames["embedded_fe"]
        rows["embedded_fd"] = frames["embedded_fd"]
        rows["embedded_fc"] = frames["embedded_fc"]
        rows["power_on_wake_preamble"] = b"\xfe\xfe\xfe\xfe" + frames["get_freq"]
        rows["truncated"] = b"\xfe\xfe" + bytes((addr,))
        for key, frame in rows.items():
            with pytest.raises(TxInterlockRefusal) as excinfo:
                check_receive_only_frame(profile, addr, frame)
            assert excinfo.value.reason_code == "receive_only", key


class TestReceiveOnlyRuntimeSeats:
    """Each raw-send seat refuses before the wire, with zero bytes sent."""

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_set_ptt_true_refused(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.set_ptt(True)
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_cw_text_refused_at_public_seat(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._civ_runtime.send_civ_raw(  # noqa: SLF001
                FRAMES[model]["cw_text_hi"], wait_response=False
            )
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_vox_on_refused_at_transaction_seat(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.send_civ_transaction(
                0x16, sub=0x46, data=b"\x01", expect="none"
            )
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_tuner_start_refused_at_execute_seat(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._execute_civ_raw(  # noqa: SLF001
                FRAMES[model]["tuner_start"], wait_response=False
            )
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_voice_memory_start_refused_at_runtime_transaction_seat(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._civ_runtime.execute_civ_transaction(  # noqa: SLF001
                FRAMES[model]["voice_start"], expect="none"
            )
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_mod_write_refused_fire_and_forget(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._send_civ_raw(  # noqa: SLF001
                FRAMES[model]["mod_write"],
                wait_response=False,
                wait_dispatch=False,
            )
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_dv_data_scan_memory_freq_writes_refused(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        frames = FRAMES[model]
        for key in ("dv_data", "scan_start", "memory_write"):
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio.send_civ_raw_fire_and_forget(frames[key])
            assert excinfo.value.reason_code == "receive_only", key
            assert transport.sent_packets == [], key

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_freq_write_refused_at_public_command_seat(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.send_civ(0x05, data=bytes.fromhex("0040071400"))
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_cmd29_ptt_on_refused(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._civ_runtime.execute_civ_raw(  # noqa: SLF001
                FRAMES[model]["ptt_on_cmd29"], wait_response=False
            )
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_framing_refusals_reach_no_wire(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        frames = FRAMES[model]
        _, addr = MODEL_FILES[model]
        other_addr = next(a for m, (_, a) in MODEL_FILES.items() if m != model)
        rows = {
            "read_with_extra_byte": frames["get_freq_extra"],
            "wrapped_read": frames["read_cmd29"],
            "other_destination": (
                bytes((0xFE, 0xFE, other_addr, CONTROLLER_ADDR)) + b"\x1c\x00\x01\xfd"
            ),
            "two_frames": frames["ptt_off"] + frames["ptt_off"],
            "embedded_fe": frames["embedded_fe"],
            "embedded_fd": frames["embedded_fd"],
            "embedded_fc": frames["embedded_fc"],
            "power_on_wake_preamble": b"\xfe\xfe\xfe\xfe" + frames["get_freq"],
            "truncated": b"\xfe\xfe" + bytes((addr,)),
        }
        for key, frame in rows.items():
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio._send_civ_raw(frame, wait_response=False)  # noqa: SLF001
            assert excinfo.value.reason_code == "receive_only", key
            assert transport.sent_packets == [], key

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_wire_seat_refuses_on_its_own(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        """The last seat holds even for a caller that skipped the earlier ones."""
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        frame = FRAMES[model]["ptt_on_cmd29"]
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._civ_runtime._send_ptt_accounted(  # noqa: SLF001
                transport, frame, parse_civ_frame(frame), frame
            )
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []


class TestReceiveOnlyAdmittedPass:
    """Reads, stops, releases and allowed writes still reach the transport."""

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_declared_reads_pass(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        frames = FRAMES[model]
        for key in ("get_freq", "get_mode", "vox_read", "tuner_read", "mod_read"):
            assert (
                await radio._send_civ_raw(frames[key], wait_response=False)  # noqa: SLF001
                is None
            ), key
            assert transport.sent_packets[-1].endswith(frames[key]), key

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_stops_pass(self, tmp_path: pathlib.Path, model: str) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        frames = FRAMES[model]
        for key in (
            "ptt_off",
            "tuner_off",
            "voice_stop",
            "cw_stop",
            "ptt_off_cmd29",
            "tuner_off_cmd29",
            "voice_stop_cmd29",
            "cw_stop_cmd29",
        ):
            assert (
                await radio._send_civ_raw(frames[key], wait_response=False)  # noqa: SLF001
                is None
            ), key
            assert transport.sent_packets[-1].endswith(frames[key]), key

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_set_ptt_false_reaches_transport(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        await radio.set_ptt(False)
        assert transport.sent_packets[-1].endswith(FRAMES[model]["ptt_off"])

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_managed_release_reaches_transport(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        assert radio._civ_runtime.capture_managed_port(  # noqa: SLF001
            1, lambda _observation: None
        )
        await radio._civ_runtime.write_managed_ptt(  # noqa: SLF001
            FRAMES[model]["ptt_off"], 1, is_current=lambda: True
        )
        assert transport.sent_packets[-1].endswith(FRAMES[model]["ptt_off"])

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_managed_ptt_on_refused_before_port_check(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._civ_runtime.write_managed_ptt(  # noqa: SLF001
                FRAMES[model]["ptt_on"], 999, is_current=lambda: True
            )
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_allowed_write_passes_byte_for_byte(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(
            tmp_path, model, allowed=(bytes.fromhex("271001"),)
        )
        radio, transport = _connected_radio(profile)
        frames = FRAMES[model]
        assert (
            await radio._send_civ_raw(frames["allowed_write"], wait_response=False)  # noqa: SLF001
            is None
        )
        assert transport.sent_packets[-1].endswith(frames["allowed_write"])
        for key in ("allowed_write_extra", "allowed_write_prefix"):
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio._send_civ_raw(frames[key], wait_response=False)  # noqa: SLF001
            assert excinfo.value.reason_code == "receive_only", key
        assert transport.sent_packets[-1].endswith(frames["allowed_write"])

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_set_ptt_true_refused_without_ptt_on_declared(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(tmp_path, model)
        assert "ptt_on" in profile.command_names
        assert profile.command_map is not None and profile.command_map.has("ptt_on")
        stripped_map = CommandMap(
            {
                name: profile.command_map.get(name)
                for name in profile.command_map
                if name != "ptt_on"
            }
        )
        synthetic = dataclasses.replace(
            profile,
            command_names=profile.command_names - {"ptt_on"},
            command_map=stripped_map,
        )
        radio, transport = _connected_radio(synthetic)
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.set_ptt(True)
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_unchanged_profiles_still_transmit(self, model: str) -> None:
        profile = discover_rigs(RIGS_DIR)[model].to_profile()
        assert profile.receive_only is None
        radio, transport = _connected_radio(profile)
        await radio.set_ptt(True)
        assert transport.sent_packets[-1].endswith(FRAMES[model]["ptt_on"])
        await radio.send_civ(
            0x05, data=bytes.fromhex("0040071400"), wait_response=False
        )
        assert transport.sent_packets[-1].endswith(FRAMES[model]["freq_write"])


def _write_loader_variant(
    tmp_path: pathlib.Path, base: str, extra: str, name: str
) -> pathlib.Path:
    return _write_rig(tmp_path / name, base + extra)


class TestReceiveOnlyLoader:
    """Strict table validation in the style of the neighbouring loaders."""

    def test_absent_table_loads_none(self) -> None:
        config = discover_rigs(RIGS_DIR)["IC-7300"]
        assert config.receive_only is None
        assert config.to_profile().receive_only is None

    def test_valid_table_loads_exact_bodies(self, tmp_path: pathlib.Path) -> None:
        profile = _load_receive_only_profile(
            tmp_path, "IC-7300", allowed=(bytes.fromhex("271001"),)
        )
        assert profile.receive_only == ReceiveOnlySpec(
            allowed_writes=(bytes.fromhex("271001"),)
        )

    def test_empty_allowed_writes_loads_empty(self, tmp_path: pathlib.Path) -> None:
        profile = _load_receive_only_profile(tmp_path, "IC-705")
        assert profile.receive_only == ReceiveOnlySpec(allowed_writes=())

    def test_unknown_key_is_load_error(self, tmp_path: pathlib.Path) -> None:
        base = _receive_only_toml("IC-7300")
        path = _write_loader_variant(
            tmp_path, base, "unexpected = 1\n", "rx-unknown.toml"
        )
        with pytest.raises(RigLoadError, match="unknown key"):
            load_rig(path)

    def test_missing_allowed_writes_is_load_error(self, tmp_path: pathlib.Path) -> None:
        filename, _ = MODEL_FILES["IC-7300"]
        lines = (RIGS_DIR / filename).read_text().splitlines(keepends=True)
        kept = "".join(line for line in lines if line.strip() not in ('"tx",', '"tx"'))
        path = _write_loader_variant(
            tmp_path, kept, "\n[receive_only]\n", "rx-missing.toml"
        )
        with pytest.raises(RigLoadError, match="allowed_writes.*required"):
            load_rig(path)

    def test_non_list_allowed_writes_is_load_error(
        self, tmp_path: pathlib.Path
    ) -> None:
        base = _receive_only_toml("IC-7300")
        text = base.replace("allowed_writes = []", 'allowed_writes = "nope"')
        path = _write_loader_variant(tmp_path, text, "", "rx-scalar.toml")
        with pytest.raises(RigLoadError, match="must be a list"):
            load_rig(path)

    @pytest.mark.parametrize("bad", ["0x03", "[]", "[true]", "[0x300]"])
    def test_bad_bodies_are_load_errors(self, tmp_path: pathlib.Path, bad: str) -> None:
        base = _receive_only_toml("IC-7300")
        text = base.replace("allowed_writes = []", f"allowed_writes = [{bad}]")
        path = _write_loader_variant(tmp_path, text, "", f"rx-bad-{len(bad)}.toml")
        with pytest.raises(RigLoadError):
            load_rig(path)

    @pytest.mark.parametrize("marker", ["0xFE", "0xFD", "0xFC"])
    def test_frame_markers_inside_body_are_load_errors(
        self, tmp_path: pathlib.Path, marker: str
    ) -> None:
        base = _receive_only_toml("IC-7300")
        text = base.replace(
            "allowed_writes = []", f"allowed_writes = [[0x03, {marker}]]"
        )
        path = _write_loader_variant(tmp_path, text, "", "rx-marker.toml")
        with pytest.raises(RigLoadError, match="FE/FD/FC"):
            load_rig(path)

    def test_tx_capability_conflicts(self, tmp_path: pathlib.Path) -> None:
        filename, _ = MODEL_FILES["IC-9700"]
        base = (RIGS_DIR / filename).read_text()
        path = _write_loader_variant(
            tmp_path, base, "\n[receive_only]\nallowed_writes = []\n", "rx-tx.toml"
        )
        with pytest.raises(RigLoadError, match="conflicts with the tx capability"):
            load_rig(path)

    def test_non_civ_protocol_is_load_error(self, tmp_path: pathlib.Path) -> None:
        base = (RIGS_DIR / "ftx1.toml").read_text()
        path = _write_loader_variant(
            tmp_path, base, "\n[receive_only]\nallowed_writes = []\n", "rx-cat.toml"
        )
        with pytest.raises(RigLoadError, match="CI-V protocol only"):
            load_rig(path)

    def test_refusal_is_the_existing_exception(self) -> None:
        assert issubclass(TxInterlockRefusal, CommandError)
        refusal = TxInterlockRefusal("plain message", reason_code="receive_only")
        assert refusal.reason_code == "receive_only"
        assert isinstance(refusal, CommandError)

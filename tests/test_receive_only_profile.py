"""Receive-only profiles (MOR-7002, part 1).

A radio profile can declare that the radio is used for receive only via
the optional top-level ``[receive_only]`` TOML table. For such a profile
Core sends only the exact CI-V bodies in ``allowed`` — reads and writes
alike, nothing derived from ``get_*`` names — plus a stop (PTT off,
tuner off, voice memory stop, CW stop). Everything else is refused with
the existing ``TxInterlockRefusal`` (``reason_code`` ``"receive_only"``)
before a byte reaches the transport.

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
from _helpers import wrap_civ_in_udp

from rigplane.backends.ic7300.serial import Ic7300SerialRadio
from rigplane.commands import CONTROLLER_ADDR, parse_civ_frame
from rigplane.commands.command_map import CommandMap, ReverseCommandIndex
from rigplane.commands.commander import IcomCommander
from rigplane.commands.cw import stop_cw
from rigplane.commands.system import set_tuner_status
from rigplane.core.acquisition_scheduler import (
    AcquisitionPriority,
    AcquisitionQuery,
    AcquisitionRequest,
    IcomCivAcquisitionExecutor,
)
from rigplane.core.exceptions import CommandError
from rigplane.core.state_acquisition_policy import AcquisitionPolicy
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.tx_interlock_contract import civ_body_starts_or_arms_transmission
from rigplane.profiles import RadioProfile, ReceiveOnlySpec
from rigplane.profiles.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.runtime._dual_rx_runtime import (
    RECEIVER_ADMISSION,
    ReceiverAdmission,
)
from rigplane.runtime.local_tx_work import LocalTxWorkRunner
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime._state_queries import acquisition_query_resolver_for_profile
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
    return "".join(kept) + f"\n[receive_only]\nallowed = [{bodies}]\n"


def _declared_read_bodies(model: str) -> tuple[bytes, ...]:
    """Every ``get_*`` body the shipped profile declares, for its ``allowed`` list."""
    profile = discover_rigs(RIGS_DIR)[model].to_profile()
    assert profile.command_map is not None
    return tuple(
        bytes(profile.command_map.get(name))
        for name in profile.command_map
        if name.startswith("get_")
    )


def _load_receive_only_profile(
    tmp_path: pathlib.Path, model: str, *, allowed: tuple[bytes, ...] = ()
) -> RadioProfile:
    """A receive-only variant of a shipped rig, admitting only ``allowed``.

    The file itself lists every declared read, as the loader demands; the
    list is narrowed afterwards so a test can name the few bodies it needs.
    """
    filename, _ = MODEL_FILES[model]
    stem = filename.removesuffix(".toml")
    listed = (*_declared_read_bodies(model), *allowed)
    path = _write_rig(
        tmp_path / f"{stem}-receive-only.toml",
        _receive_only_toml(model, allowed=listed),
    )
    config = load_rig(path)
    assert "tx" not in config.capabilities
    profile = config.to_profile()
    assert profile.receive_only == ReceiveOnlySpec(allowed=frozenset(listed))
    return dataclasses.replace(
        profile, receive_only=ReceiveOnlySpec(allowed=frozenset(allowed))
    )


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
            assert (
                check_receive_only_frame(profile.receive_only_bodies, addr, frame)
                is None
            ), frame.hex(" ")

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    def test_every_listed_declared_read_passes(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        """A declared ``get_*`` body passes only when ``allowed`` names it."""
        profile = _load_receive_only_profile(
            tmp_path, model, allowed=_declared_read_bodies(model)
        )
        _, addr = MODEL_FILES[model]
        assert profile.command_map is not None
        get_names = [name for name in profile.command_map if name.startswith("get_")]
        assert get_names, "fixture assumption: the profile declares reads"
        for name in get_names:
            body = bytes(profile.command_map.get(name))
            frame = bytes((0xFE, 0xFE, addr, CONTROLLER_ADDR)) + body + b"\xfd"
            assert (
                check_receive_only_frame(profile.receive_only_bodies, addr, frame)
                is None
            ), name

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
            assert (
                check_receive_only_frame(profile.receive_only_bodies, addr, frames[key])
                is None
            ), key

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    def test_allowed_passes_only_byte_for_byte(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(
            tmp_path, model, allowed=(bytes.fromhex("271001"),)
        )
        _, addr = MODEL_FILES[model]
        frames = FRAMES[model]
        assert (
            check_receive_only_frame(
                profile.receive_only_bodies, addr, frames["allowed_write"]
            )
            is None
        )
        for key in ("allowed_write_extra", "allowed_write_prefix", "ptt_on_cmd29"):
            with pytest.raises(TxInterlockRefusal) as excinfo:
                check_receive_only_frame(profile.receive_only_bodies, addr, frames[key])
            assert excinfo.value.reason_code == "receive_only", key

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    def test_refusal_matrix(self, tmp_path: pathlib.Path, model: str) -> None:
        profile = _load_receive_only_profile(tmp_path, model)
        _, addr = MODEL_FILES[model]
        frames = FRAMES[model]
        rows = dict(_refusal_frames(model))
        rows["unlisted_read"] = frames["get_freq"]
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
                check_receive_only_frame(profile.receive_only_bodies, addr, frame)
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
        radio, transport = _connected_radio(
            _load_receive_only_profile(
                tmp_path, model, allowed=_declared_read_bodies(model)
            )
        )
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
        listed = (*_declared_read_bodies("IC-7300"), bytes.fromhex("271001"))
        text = _receive_only_toml("IC-7300", allowed=listed)
        path = _write_loader_variant(tmp_path, text, "", "rx-valid.toml")
        profile = load_rig(path).to_profile()
        assert profile.receive_only_bodies == frozenset(listed)

    def test_unlisted_read_is_load_error(self, tmp_path: pathlib.Path) -> None:
        listed = [
            body for body in _declared_read_bodies("IC-7300") if body != b"\x19\x00"
        ]
        text = _receive_only_toml("IC-7300", allowed=tuple(listed))
        path = _write_loader_variant(tmp_path, text, "", "rx-unlisted.toml")
        with pytest.raises(RigLoadError, match="does not list.*get_transceiver_id"):
            load_rig(path)

    def test_read_with_value_variants_is_load_error(
        self, tmp_path: pathlib.Path
    ) -> None:
        text = _receive_only_toml("IC-7300", allowed=_declared_read_bodies("IC-7300"))
        row = "get_transceiver_id = [0x19, 0x00]"
        assert row in text, "fixture assumption: the identity row"
        text = text.replace(
            row,
            "get_transceiver_id = { bytes = [0x19, 0x00], "
            'value_variants = { "1" = [0x19, 0x00, 0x01] } }',
        )
        path = _write_loader_variant(tmp_path, text, "", "rx-read-variants.toml")
        with pytest.raises(RigLoadError, match="value_variants.*get_transceiver_id"):
            load_rig(path)

    def test_cmd29_routes_are_load_error(self, tmp_path: pathlib.Path) -> None:
        text = _receive_only_toml("IC-7300", allowed=_declared_read_bodies("IC-7300"))
        path = _write_loader_variant(
            tmp_path, text, "\n[cmd29]\nroutes = [[0x11]]\n", "rx-cmd29.toml"
        )
        with pytest.raises(RigLoadError, match="cmd29"):
            load_rig(path)

    @pytest.mark.parametrize(
        ("row", "name"),
        [
            ("stop_cw = [0x17]", "stop_cw"),
            ("set_tuner_status = [0x1C, 0x01]", "set_tuner_status"),
        ],
    )
    def test_cat_shaped_stop_is_load_error(
        self, tmp_path: pathlib.Path, row: str, name: str
    ) -> None:
        text = _receive_only_toml("IC-7300", allowed=_declared_read_bodies("IC-7300"))
        assert row in text, "fixture assumption: the release row"
        text = text.replace(row, f'{name} = {{ cat = {{ write = "KY;" }} }}')
        path = _write_loader_variant(tmp_path, text, "", f"rx-cat-{name}.toml")
        with pytest.raises(RigLoadError, match=f"admits only {name}"):
            load_rig(path)

    def test_unknown_key_is_load_error(self, tmp_path: pathlib.Path) -> None:
        base = _receive_only_toml("IC-7300")
        path = _write_loader_variant(
            tmp_path, base, "unexpected = 1\n", "rx-unknown.toml"
        )
        with pytest.raises(RigLoadError, match="unknown key"):
            load_rig(path)

    def test_missing_allowed_is_load_error(self, tmp_path: pathlib.Path) -> None:
        filename, _ = MODEL_FILES["IC-7300"]
        lines = (RIGS_DIR / filename).read_text().splitlines(keepends=True)
        kept = "".join(line for line in lines if line.strip() not in ('"tx",', '"tx"'))
        path = _write_loader_variant(
            tmp_path, kept, "\n[receive_only]\n", "rx-missing.toml"
        )
        with pytest.raises(RigLoadError, match="allowed.*required"):
            load_rig(path)

    def test_non_list_allowed_is_load_error(self, tmp_path: pathlib.Path) -> None:
        base = _receive_only_toml("IC-7300")
        text = base.replace("allowed = []", 'allowed = "nope"')
        path = _write_loader_variant(tmp_path, text, "", "rx-scalar.toml")
        with pytest.raises(RigLoadError, match="must be a list"):
            load_rig(path)

    @pytest.mark.parametrize("bad", ["0x03", "[]", "[true]", "[0x300]"])
    def test_bad_bodies_are_load_errors(self, tmp_path: pathlib.Path, bad: str) -> None:
        base = _receive_only_toml("IC-7300")
        text = base.replace("allowed = []", f"allowed = [{bad}]")
        path = _write_loader_variant(tmp_path, text, "", f"rx-bad-{len(bad)}.toml")
        with pytest.raises(RigLoadError):
            load_rig(path)

    @pytest.mark.parametrize("marker", ["0xFE", "0xFD", "0xFC"])
    def test_frame_markers_inside_body_are_load_errors(
        self, tmp_path: pathlib.Path, marker: str
    ) -> None:
        base = _receive_only_toml("IC-7300")
        text = base.replace("allowed = []", f"allowed = [[0x03, {marker}]]")
        path = _write_loader_variant(tmp_path, text, "", "rx-marker.toml")
        with pytest.raises(RigLoadError, match="FE/FD/FC"):
            load_rig(path)

    def test_tx_capability_conflicts(self, tmp_path: pathlib.Path) -> None:
        filename, _ = MODEL_FILES["IC-9700"]
        base = (RIGS_DIR / filename).read_text()
        path = _write_loader_variant(
            tmp_path, base, "\n[receive_only]\nallowed = []\n", "rx-tx.toml"
        )
        with pytest.raises(RigLoadError, match="conflicts with the tx capability"):
            load_rig(path)

    def test_non_civ_protocol_is_load_error(self, tmp_path: pathlib.Path) -> None:
        base = (RIGS_DIR / "ftx1.toml").read_text()
        path = _write_loader_variant(
            tmp_path, base, "\n[receive_only]\nallowed = []\n", "rx-cat.toml"
        )
        with pytest.raises(RigLoadError, match="CI-V protocol only"):
            load_rig(path)

    def test_tx_starting_allowed_is_load_error(self, tmp_path: pathlib.Path) -> None:
        base = _receive_only_toml("IC-7300").replace(
            "allowed = []", "allowed = [[0x1C, 0x00, 0x01]]"
        )
        path = _write_loader_variant(tmp_path, base, "", "rx-tx-write.toml")
        with pytest.raises(RigLoadError, match="starts or arms a transmission"):
            load_rig(path)

    def test_receiver_prefix_allowed_is_load_error(
        self, tmp_path: pathlib.Path
    ) -> None:
        base = _receive_only_toml("IC-7300").replace(
            "allowed = []", "allowed = [[0x29, 0x00, 0x03]]"
        )
        path = _write_loader_variant(tmp_path, base, "", "rx-29-write.toml")
        with pytest.raises(RigLoadError, match="begins with 0x29"):
            load_rig(path)

    def test_missing_ptt_off_is_load_error(self, tmp_path: pathlib.Path) -> None:
        filename, _ = MODEL_FILES["IC-7300"]
        lines = (RIGS_DIR / filename).read_text().splitlines(keepends=True)
        kept = [
            line
            for line in lines
            if line.strip() not in ('"tx",', '"tx"')
            and not line.startswith("ptt_off = ")
        ]
        assert len(kept) == len(lines) - 2, "fixture assumption: one tx, one ptt_off"
        path = _write_loader_variant(
            tmp_path,
            "".join(kept) + "\n[receive_only]\nallowed = []\n",
            "",
            "rx-no-ptt-off.toml",
        )
        with pytest.raises(RigLoadError, match="requires ptt_off"):
            load_rig(path)

    def test_wrong_ptt_off_is_load_error(self, tmp_path: pathlib.Path) -> None:
        base = _receive_only_toml("IC-7300").replace(
            "ptt_off = [0x1C, 0x00, 0x00]", "ptt_off = [0x1C, 0x00, 0x01]"
        )
        path = _write_loader_variant(tmp_path, base, "", "rx-bad-ptt-off.toml")
        with pytest.raises(RigLoadError, match="admits only ptt_off"):
            load_rig(path)

    def test_wrong_stop_cw_is_load_error(self, tmp_path: pathlib.Path) -> None:
        base = _receive_only_toml("IC-7300").replace(
            "stop_cw = [0x17]", "stop_cw = [0x17, 0x02]"
        )
        assert "stop_cw = [0x17, 0x02]" in base, "fixture assumption: stop_cw row"
        path = _write_loader_variant(tmp_path, base, "", "rx-bad-stop-cw.toml")
        with pytest.raises(RigLoadError, match="admits only stop_cw"):
            load_rig(path)

    def test_wrong_set_tuner_status_is_load_error(self, tmp_path: pathlib.Path) -> None:
        base = _receive_only_toml("IC-7300").replace(
            "set_tuner_status = [0x1C, 0x01]",
            "set_tuner_status = [0x1C, 0x01, 0x02]",
        )
        assert "set_tuner_status = [0x1C, 0x01, 0x02]" in base, (
            "fixture assumption: set_tuner_status row"
        )
        path = _write_loader_variant(tmp_path, base, "", "rx-bad-tuner.toml")
        with pytest.raises(RigLoadError, match="admits only set_tuner_status"):
            load_rig(path)

    def test_ptt_off_with_value_variants_is_load_error(
        self, tmp_path: pathlib.Path
    ) -> None:
        base = _receive_only_toml("IC-7300").replace(
            "ptt_off = [0x1C, 0x00, 0x00]",
            "ptt_off = { bytes = [0x1C, 0x00, 0x00], "
            'value_variants = { "0" = [0x1C, 0x00, 0x00, 0x00] } }',
        )
        path = _write_loader_variant(tmp_path, base, "", "rx-ptt-off-variants.toml")
        with pytest.raises(RigLoadError, match="no value_variants"):
            load_rig(path)

    def test_stop_cw_with_value_variants_is_load_error(
        self, tmp_path: pathlib.Path
    ) -> None:
        base = _receive_only_toml("IC-7300").replace(
            "stop_cw = [0x17]",
            'stop_cw = { bytes = [0x17], value_variants = { "0" = [0x17, 0xFF] } }',
        )
        path = _write_loader_variant(tmp_path, base, "", "rx-stop-cw-variants.toml")
        with pytest.raises(RigLoadError, match="no value_variants"):
            load_rig(path)

    def test_set_tuner_status_with_value_variants_is_load_error(
        self, tmp_path: pathlib.Path
    ) -> None:
        base = _receive_only_toml("IC-7300").replace(
            "set_tuner_status = [0x1C, 0x01]",
            "set_tuner_status = { bytes = [0x1C, 0x01], "
            'value_variants = { "0" = [0x1C, 0x01, 0x00] } }',
        )
        path = _write_loader_variant(tmp_path, base, "", "rx-tuner-variants.toml")
        with pytest.raises(RigLoadError, match="no value_variants"):
            load_rig(path)

    def test_refusal_is_the_existing_exception(self) -> None:
        assert issubclass(TxInterlockRefusal, CommandError)
        refusal = TxInterlockRefusal("plain message", reason_code="receive_only")
        assert refusal.reason_code == "receive_only"
        assert isinstance(refusal, CommandError)


class TestTxStartPredicate:
    """The pure transmission-start rule, body by body (hand-written)."""

    @pytest.mark.parametrize(
        ("body_hex", "expected"),
        [
            ("", False),
            ("03", False),
            ("07", False),
            ("0700", False),
            ("1A050116", False),
            # PTT: data other than exactly 00 starts one; the bare read not.
            ("1C00", False),
            ("1C0000", False),
            ("1C0001", True),
            ("1C00FF", True),
            ("1C01", False),
            ("1C0100", False),
            ("1C0102", True),
            ("1C02", False),
            ("1C0201", False),
            # CW: anything but exactly FF, the bare 17 included.
            ("17", True),
            ("17FF", False),
            ("174849", True),
            # Voice memory: data other than exactly 00, the bare 28 00 in.
            ("28", False),
            ("2800", True),
            ("280000", False),
            ("280001", True),
            ("2801", False),
            # DV data: 22 00 with or without data.
            ("2200", True),
            ("220001", True),
            ("2201", False),
            # VOX / anti-VOX: data other than exactly 00; bare read not.
            ("1646", False),
            ("164600", False),
            ("164601", True),
            ("1647", False),
            ("164700", False),
            ("164701", True),
            ("1645", False),
        ],
    )
    def test_bare_bodies(self, body_hex: str, expected: bool) -> None:
        assert civ_body_starts_or_arms_transmission(bytes.fromhex(body_hex)) is expected


class TestReceiveOnlyAbortRelease:
    """Release must always work: the abort frames stay admitted (MOR-7002)."""

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    def test_abort_frames_are_admitted_stops(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(tmp_path, model)
        assert profile.command_map is not None
        _, addr = MODEL_FILES[model]
        assert profile.supports_command("stop_cw")
        assert profile.supports_command("set_tuner_status")
        # The abort operations build these exact hand-written frames.
        assert (
            stop_cw(to_addr=addr, cmd_map=profile.command_map)
            == FRAMES[model]["cw_stop"]
        )
        assert (
            set_tuner_status(0, to_addr=addr, cmd_map=profile.command_map)
            == FRAMES[model]["tuner_off"]
        )
        for key in ("cw_stop", "tuner_off"):
            assert (
                check_receive_only_frame(
                    profile.receive_only_bodies, addr, FRAMES[model][key]
                )
                is None
            ), key

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_abort_operations_reach_transport(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        _, addr = MODEL_FILES[model]
        # stop_cw_text waits for the ACK: the pump routes the canned one.
        ack = wrap_civ_in_udp(bytes.fromhex(f"FEFEE0{addr:02X}FBFD"))
        radio._civ_runtime.start_pump()  # noqa: SLF001
        try:
            transport.queue_response_on_send(1, ack)
            await radio.stop_cw_text()
        finally:
            await radio._civ_runtime.stop_pump()  # noqa: SLF001
        assert transport.sent_packets[-1].endswith(FRAMES[model]["cw_stop"])
        await radio.set_tuner_status(0)
        assert transport.sent_packets[-1].endswith(FRAMES[model]["tuner_off"])


def _unlisted_identity_profile(tmp_path: pathlib.Path) -> RadioProfile:
    """A profile whose identity read is not in ``allowed`` (loader bypassed)."""
    profile = _load_receive_only_profile(tmp_path, "IC-7300")
    assert profile.command_map is not None
    entries = {
        name: tuple(profile.command_map.get(name)) for name in profile.command_map
    }
    entries["get_transceiver_id"] = (0x05, 0x00, 0x40, 0x07, 0x14, 0x00)
    command_map = CommandMap(entries)
    return dataclasses.replace(
        profile,
        command_map=command_map,
        reverse_index=ReverseCommandIndex(command_map),
    )


class TestReceiveOnlyUnlistedIdentity:
    """An unlisted ``get_*`` command is refused — even the identity read."""

    UNLISTED_IDENTITY_BODY = bytes.fromhex("050040071400")

    def test_unlisted_get_body_refuses(self, tmp_path: pathlib.Path) -> None:
        profile = _unlisted_identity_profile(tmp_path)
        _, addr = MODEL_FILES["IC-7300"]
        assert profile.command_map is not None
        assert (
            bytes(profile.command_map.get("get_transceiver_id"))
            == self.UNLISTED_IDENTITY_BODY
        )
        frame = (
            bytes((0xFE, 0xFE, addr, CONTROLLER_ADDR))
            + self.UNLISTED_IDENTITY_BODY
            + b"\xfd"
        )
        with pytest.raises(TxInterlockRefusal) as excinfo:
            check_receive_only_frame(profile.receive_only_bodies, addr, frame)
        assert excinfo.value.reason_code == "receive_only"

    async def test_unlisted_identity_read_sends_nothing_over_network(
        self, tmp_path: pathlib.Path
    ) -> None:
        profile = _unlisted_identity_profile(tmp_path)
        _, addr = MODEL_FILES["IC-7300"]
        radio, transport = _connected_radio(profile)
        assert (
            radio._commands.get_transceiver_id(to_addr=addr)  # noqa: SLF001
            == bytes.fromhex(f"FEFE{addr:02X}E0050040071400FD")
        )
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._read_lan_identity_payload()  # noqa: SLF001
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []

    async def test_unlisted_identity_read_sends_nothing_over_usb(
        self, tmp_path: pathlib.Path
    ) -> None:
        profile = _unlisted_identity_profile(tmp_path)
        _, addr = MODEL_FILES["IC-7300"]
        radio = Ic7300SerialRadio(device="/dev/ttyUSB0", profile=profile)
        radio._civ_min_interval = 0  # noqa: SLF001 — no pacing sleeps in tests
        transport = MockTransport()
        radio._civ_transport = transport  # type: ignore[assignment]
        fake_connected(radio)
        assert (
            radio._commands.get_transceiver_id(to_addr=addr)  # noqa: SLF001
            == bytes.fromhex(f"FEFE{addr:02X}E0050040071400FD")
        )
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._read_serial_identity_payload()
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []


class TestReceiveOnlyEarlyRefusal:
    """The early seats refuse before the commander queues anything.

    A REAL running commander sits over the fake transport: the refusal
    below must raise and leave the commander queue empty. Without the
    early check the frame would enqueue (no raise here) and only the
    last seat would refuse it — so this test fails exactly when the
    early line is removed.
    """

    @staticmethod
    def _tx_start_rows(model: str) -> dict[str, bytes]:
        frames = FRAMES[model]
        return {
            "ptt_on": frames["ptt_on"],
            "cw_text": frames["cw_text_hi"],
            "vox_on": frames["vox_on"],
            "tuner_start": frames["tuner_start"],
            "voice_start": frames["voice_start"],
            "dv_data": frames["dv_data"],
            "ptt_on_cmd29": frames["ptt_on_cmd29"],
        }

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_early_rows_queue_nothing(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        commander = IcomCommander(radio._civ_runtime.execute_civ_raw)  # noqa: SLF001
        radio._commander = commander  # noqa: SLF001
        commander.start()
        try:
            for key, frame in self._tx_start_rows(model).items():
                with pytest.raises(TxInterlockRefusal) as excinfo:
                    await radio._send_civ_raw(  # noqa: SLF001
                        frame, wait_response=False, wait_dispatch=False
                    )
                assert excinfo.value.reason_code == "receive_only", key
                assert transport.sent_packets == [], key
                assert commander._queue is not None  # noqa: SLF001
                assert commander._queue.qsize() == 0, key  # noqa: SLF001
                assert commander._pending_by_key == {}, key  # noqa: SLF001
        finally:
            await commander.stop()
            radio._commander = None  # noqa: SLF001

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_listed_tx_body_still_refuses_early(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        """A TX-starting body refuses even when a list admits it."""
        profile = _load_receive_only_profile(tmp_path, model)
        listed = dataclasses.replace(
            profile, receive_only=ReceiveOnlySpec(allowed=frozenset({b"\x1c\x00\x01"}))
        )
        assert listed.receive_only_bodies is not None
        assert b"\x1c\x00\x01" in listed.receive_only_bodies
        radio, transport = _connected_radio(listed)
        commander = IcomCommander(radio._civ_runtime.execute_civ_raw)  # noqa: SLF001
        radio._commander = commander  # noqa: SLF001
        commander.start()
        try:
            _, addr = MODEL_FILES[model]
            frame = bytes((0xFE, 0xFE, addr, CONTROLLER_ADDR)) + b"\x1c\x00\x01\xfd"
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio._send_civ_raw(  # noqa: SLF001
                    frame, wait_response=False, wait_dispatch=False
                )
            assert excinfo.value.reason_code == "receive_only"
            assert transport.sent_packets == []
            assert commander._queue is not None  # noqa: SLF001
            assert commander._queue.qsize() == 0  # noqa: SLF001
            # The 0x29-wrapped twin refuses early too, although the
            # identical body sits in the allowed list of no profile.
            wrapped = dataclasses.replace(
                profile,
                receive_only=ReceiveOnlySpec(
                    allowed=frozenset({bytes.fromhex("29001C0001")})
                ),
            )
            assert wrapped.receive_only_bodies is not None
            assert bytes.fromhex("29001C0001") in wrapped.receive_only_bodies
            radio2, transport2 = _connected_radio(wrapped)
            radio2._commander = commander  # noqa: SLF001
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio2._send_civ_raw(  # noqa: SLF001
                    FRAMES[model]["ptt_on_cmd29"],
                    wait_response=False,
                    wait_dispatch=False,
                )
            assert excinfo.value.reason_code == "receive_only"
            assert transport2.sent_packets == []
            assert commander._queue.qsize() == 0  # noqa: SLF001
        finally:
            await commander.stop()
            radio._commander = None  # noqa: SLF001

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_refused_read_queues_nothing(
        self,
        tmp_path: pathlib.Path,
        model: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The read seat refuses before the receipt exists or anything queues."""
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        commander = IcomCommander(radio._civ_runtime.execute_civ_raw)  # noqa: SLF001
        radio._commander = commander  # noqa: SLF001
        commander.start()
        # Without the early line the read still raises at the late seat but
        # only after commander.send queued it: the spy catches the queueing.
        queued: list[bytes] = []
        original_send = commander.send

        async def spy_send(payload: bytes, **kwargs: object) -> object:
            queued.append(payload)
            return await original_send(payload, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(commander, "send", spy_send)
        try:
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio._civ_runtime.read_civ_after_dispatch(  # noqa: SLF001
                    FRAMES[model]["get_freq_extra"]
                )
            assert excinfo.value.reason_code == "receive_only"
            assert transport.sent_packets == []
            assert queued == []
            assert commander._queue is not None  # noqa: SLF001
            assert commander._queue.qsize() == 0  # noqa: SLF001
            assert commander._pending_by_key == {}  # noqa: SLF001
        finally:
            await commander.stop()
            radio._commander = None  # noqa: SLF001

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_runtime_raw_seat_refuses_with_commander_running(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        """The runtime seat holds even when called directly, past the radio seat."""
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        commander = IcomCommander(radio._civ_runtime.execute_civ_raw)  # noqa: SLF001
        radio._commander = commander  # noqa: SLF001
        commander.start()
        try:
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio._civ_runtime._send_civ_raw(  # noqa: SLF001
                    FRAMES[model]["ptt_on"], wait_response=False, wait_dispatch=False
                )
            assert excinfo.value.reason_code == "receive_only"
            assert transport.sent_packets == []
            assert commander._queue is not None  # noqa: SLF001
            assert commander._queue.qsize() == 0  # noqa: SLF001
            assert commander._pending_by_key == {}  # noqa: SLF001
        finally:
            await commander.stop()
            radio._commander = None  # noqa: SLF001


class TestReceiveOnlyLocalTxRefusal:
    """A refused tune or CW text never enters the local transmit runner.

    The runner would mark our transmission behind the fence
    (``unrecorded_tx``) and call the key-start callback
    (``note_local_tx_start``): a refusal must happen before either.
    """

    @staticmethod
    def _fenced_radio(
        profile: RadioProfile,
    ) -> tuple[CoreRadio, MockTransport, TxAbortFence, list[int]]:
        radio, transport = _connected_radio(profile)
        fence = TxAbortFence()
        started: list[int] = []
        radio._local_tx_work = LocalTxWorkRunner(  # noqa: SLF001
            fence, on_key_start=lambda: started.append(1)
        )
        return radio, transport, fence, started

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_refused_tune_leaves_no_transmission_behind(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport, fence, started = self._fenced_radio(
            _load_receive_only_profile(tmp_path, model)
        )
        for value in (1, 2):
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio.set_tuner_status(value)
            assert excinfo.value.reason_code == "receive_only", value
        assert fence.unrecorded_tx is False
        assert started == []
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_refused_cw_text_leaves_no_transmission_behind(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport, fence, started = self._fenced_radio(
            _load_receive_only_profile(tmp_path, model)
        )
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.send_cw_text("HI")
        assert excinfo.value.reason_code == "receive_only"
        assert fence.unrecorded_tx is False
        assert started == []
        assert transport.sent_packets == []


class TestReceiveOnlyAddressing:
    """Address 00 sends nothing but stops; a moved address moves the seat."""

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_foreign_address_refuses_read_and_stop(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(tmp_path, model)
        _, addr = MODEL_FILES[model]
        radio, transport = _connected_radio(profile)
        other_addr = next(a for m, (_, a) in MODEL_FILES.items() if m != model)
        for key, body in (
            ("foreign_read", b"\x03"),
            ("foreign_stop", b"\x1c\x00\x00"),
        ):
            frame = bytes((0xFE, 0xFE, other_addr, CONTROLLER_ADDR)) + body + b"\xfd"
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio._send_civ_raw(frame, wait_response=False)  # noqa: SLF001
            assert excinfo.value.reason_code == "receive_only", key
            assert transport.sent_packets == [], key
        assert addr != other_addr

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_changed_address_moves_admission(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(tmp_path, model, allowed=(b"\x03",))
        _, default_addr = MODEL_FILES[model]
        moved = dataclasses.replace(profile, civ_addr=0x66)
        assert moved.receive_only_bodies == profile.receive_only_bodies
        radio, transport = _connected_radio(moved)
        assert radio._radio_addr == 0x66  # noqa: SLF001
        admitted = bytes((0xFE, 0xFE, 0x66, CONTROLLER_ADDR)) + b"\x03\xfd"
        assert (
            await radio._send_civ_raw(admitted, wait_response=False)  # noqa: SLF001
            is None
        )
        assert transport.sent_packets[-1].endswith(admitted)
        stale = bytes((0xFE, 0xFE, default_addr, CONTROLLER_ADDR)) + b"\x03\xfd"
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._send_civ_raw(stale, wait_response=False)  # noqa: SLF001
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets[-1].endswith(admitted)

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_broadcast_address_sends_only_stops(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        profile = _load_receive_only_profile(
            tmp_path, model, allowed=(bytes.fromhex("271001"),)
        )
        broadcast = dataclasses.replace(profile, civ_addr=0x00)
        radio, transport = _connected_radio(broadcast)
        assert radio._radio_addr == 0x00  # noqa: SLF001
        read = bytes((0xFE, 0xFE, 0x00, CONTROLLER_ADDR)) + b"\x03\xfd"
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._send_civ_raw(read, wait_response=False)  # noqa: SLF001
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []
        write = bytes((0xFE, 0xFE, 0x00, CONTROLLER_ADDR)) + b"\x27\x10\x01\xfd"
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio._send_civ_raw(write, wait_response=False)  # noqa: SLF001
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []
        stop = bytes((0xFE, 0xFE, 0x00, CONTROLLER_ADDR)) + b"\x1c\x00\x00\xfd"
        assert (
            await radio._send_civ_raw(stop, wait_response=False)  # noqa: SLF001
            is None
        )
        assert transport.sent_packets[-1].endswith(stop)


class TestReceiveOnlySelectionState:
    """A refused selection changes no state and consumes the admission."""

    async def test_refused_sub_selection_changes_nothing(
        self, tmp_path: pathlib.Path
    ) -> None:
        radio, transport = _connected_radio(
            _load_receive_only_profile(tmp_path, "IC-9700")
        )
        last_vfo = radio._last_vfo  # noqa: SLF001
        inflight = radio._receiver_select_inflight  # noqa: SLF001
        epoch = radio._vfo_selection_epoch  # noqa: SLF001
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.select_receiver("SUB")
        assert excinfo.value.reason_code == "receive_only"
        assert transport.sent_packets == []
        assert radio._last_vfo == last_vfo  # noqa: SLF001
        assert radio._receiver_select_inflight == inflight  # noqa: SLF001
        assert radio._vfo_selection_epoch == epoch  # noqa: SLF001

    async def test_refused_swap_equalize_change_nothing(
        self, tmp_path: pathlib.Path
    ) -> None:
        radio, transport = _connected_radio(
            _load_receive_only_profile(tmp_path, "IC-9700")
        )
        epoch = radio._vfo_selection_epoch  # noqa: SLF001
        for operation in (radio.swap_main_sub, radio.equalize_main_sub):
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await operation()
            assert excinfo.value.reason_code == "receive_only"
            assert radio._vfo_selection_epoch == epoch  # noqa: SLF001
        assert transport.sent_packets == []

    @pytest.mark.parametrize("model", sorted(MODEL_FILES))
    async def test_refusal_consumes_receiver_admission(
        self, tmp_path: pathlib.Path, model: str
    ) -> None:
        radio, transport = _connected_radio(_load_receive_only_profile(tmp_path, model))
        RECEIVER_ADMISSION.set(
            ReceiverAdmission(receiver=0, command=0x1C, sub=0x00, operation="probe")
        )
        try:
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio._send_civ_raw(  # noqa: SLF001
                    FRAMES[model]["ptt_on"], wait_response=False
                )
            assert excinfo.value.reason_code == "receive_only"
            assert RECEIVER_ADMISSION.get() is None
            assert transport.sent_packets == []
        finally:
            RECEIVER_ADMISSION.set(None)


async def test_unlisted_poll_does_not_stop_its_group(tmp_path: pathlib.Path) -> None:
    """Core adds the MAIN selector to 27 16; only 27 12 of this group is listed."""
    profile = _load_receive_only_profile(
        tmp_path, "IC-705", allowed=_declared_read_bodies("IC-705")
    )
    edge = FieldPath.scope_control("display", "edge")
    receiver = FieldPath.scope_control("display", "receiver")
    sent: list[AcquisitionQuery] = []

    async def send(query: AcquisitionQuery, *_: object) -> None:
        sent.append(query)

    executor = IcomCivAcquisitionExecutor(
        send, resolve_query=acquisition_query_resolver_for_profile(profile)
    )
    request = AcquisitionRequest(
        id="r1",
        paths=(edge, receiver),
        priority=AcquisitionPriority.BACKGROUND,
        reason="periodic",
        reasons=("periodic",),
        requested_at_monotonic=0.0,
        deadline_monotonic=1.0,
        max_age=1.0,
        timeout=None,
        provider="icom_civ",
        acquisition_method="poll",
        policy=AcquisitionPolicy(),
        capability_ids=(),
    )
    result = await executor.execute(request, already_sent_paths=frozenset())
    assert sent == [AcquisitionQuery(0x27, sub=0x12)]
    assert result.sent_paths == (receiver,)
    assert result.failed_paths == (edge,)

    # Listed with its selector, the same field is polled.
    listed = dataclasses.replace(
        profile,
        receive_only=ReceiveOnlySpec(
            allowed=profile.receive_only_bodies | {bytes.fromhex("271600")}
        ),
    )
    query = acquisition_query_resolver_for_profile(listed)(edge)
    assert query == AcquisitionQuery(0x27, sub=0x16, data=b"\x00")

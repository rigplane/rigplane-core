"""MOR-4433: FT-991A product profile, discovery, sim and follow-up coverage.

TDD companion to rigs/ft991a.toml: the profile loads through the real
loader, drives the CAT wire like the PR-A/PR-B fixture tests, admits and
executes equalize through the declared vfo_a_to_b primitive (follow-up A),
and reports narrow-aware admitted widths (follow-up B). Not run on the
build host here; build-host CI owns the verdict.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from rigplane.backends.discovery import _parse_yaesu_id_response
from rigplane.backends.yaesu_cat.observations import YaesuObservationAdapter
from rigplane.backends.yaesu_cat.parser import CatParseError
from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.backends.yaesu_cat.transport import CatCommandRejected
from rigplane.core.exceptions import CommandError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.core.tx_target import KnownTxTarget, UnknownTxTarget
from rigplane.profiles import resolve_radio_profile
from rigplane.profiles.rig_loader import RigLoadError, TxFuncTarget, load_rig
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.radio_poller import VfoEqualize
from rigplane.web.runtime_helpers import projected_vfo_capability_tags
from rigplane.web.server import _serialize_filter_config
from support.yaesu_ft991a_http import (
    post_command as ft991a_post_command,
    read_capabilities as ft991a_read_capabilities,
    read_info as ft991a_read_info,
    serve_ft991a_over_http,
    wait_for_state_value as ft991a_wait_for_state_value,
)
from rigplane_testkit.sim.adapters.yaesu_cat import YaesuCatSerialFake
from test_yaesu_split_vfo_profile import _http_post_command, _wait_for_state

ROOT = Path(__file__).resolve().parents[1]
RIG = ROOT / "rigs/ft991a.toml"
SIM_PROFILE = ROOT / "rigplane_testkit/sim/profiles/ft991a.toml"
FIXTURE = ROOT / "tests/fixtures/rigs/yaesu_single_rx_fixture.toml"


@pytest.fixture
def radio():
    result = YaesuCatRadio("/dev/null", profile=load_rig(RIG))
    result._transport._connected = True
    result._transport.write = AsyncMock()
    result._transport.query = AsyncMock()
    return result


# ---------------------------------------------------------------------------
# Loader: product profile through the real loader
# ---------------------------------------------------------------------------


def test_ft991a_profile_loads_with_single_receiver_topology():
    config = load_rig(RIG)
    assert config.id == "yaesu_ft991a"
    assert config.model == "FT-991A"
    assert config.receiver_count == 1
    assert config.transceiver_count == 1
    assert config.vfo_scheme == "ab"
    assert config.expected_identity_ids == ("0670",)
    assert config.default_baud == 38400
    assert config.split.write_map == {False: "2", True: "3"}
    assert config.split.read_map == {"0": False, "1": True}
    assert config.modes == (
        "LSB",
        "USB",
        "CW-U",
        "FM",
        "AM",
        "RTTY-L",
        "CW-L",
        "DATA-L",
        "RTTY-U",
        "DATA-FM",
        "FM-N",
        "DATA-U",
        "AM-N",
        "C4FM",
    )
    assert config.mode_codes == tuple("123456789ABCDE")
    assert config.to_profile().mode_families["cw"] == ("CW-U", "CW-L")


def test_ft991a_narrow_tables_come_from_the_manual_sh_table():
    config = load_rig(RIG)
    assert config.filter_width_encoding == "table_index"
    assert config.filter_width_first_code == 1
    assert config.filter_width_radio_default_code == 0
    ssb = config.filter_config["SSB"]
    assert ssb.narrow_table == (200, 400, 600, 850, 1100, 1350, 1500, 1650, 1800)
    assert ssb.table == (
        1800,
        1950,
        2100,
        2200,
        2300,
        2400,
        2500,
        2600,
        2700,
        2800,
        2900,
        3000,
        3200,
    )
    # MOR-4433: one code space per mode — the narrow and wide tables sit
    # at DIFFERENT code ranges (manual PDF p.17: SSB narrow 01-09, wide
    # 09-21; CW/RTTY/DATA narrow 01-10, wide 10-17).
    assert (ssb.first_code, ssb.narrow_first_code) == (9, 1)
    for mode in ("CW-U", "CW-L", "RTTY-L", "RTTY-U", "DATA-L", "DATA-U"):
        rule = config.filter_config[mode]
        assert rule.narrow_table and rule.table, mode
        assert (rule.first_code, rule.narrow_first_code) == (10, 1), mode


def test_predating_profiles_keep_profile_level_first_code():
    """Rules without per-table bases resolve to `[filters] first_code`."""
    for path in (FIXTURE, ROOT / "rigs/ftx1.toml"):
        config = load_rig(path)
        assert config.filter_config
        for mode, rule in config.filter_config.items():
            assert rule.first_code is None, (path, mode)
            assert rule.narrow_first_code is None, (path, mode)
        profile = config.to_profile()
        for mode in config.filter_config:
            rule = profile.resolve_filter_rule(mode)
            assert profile.resolve_filter_first_code(rule, narrow=False) == (
                profile.filter_width_first_code
            )
            assert profile.resolve_filter_first_code(rule, narrow=True) == (
                profile.filter_width_first_code
            )


def test_ft991a_declares_the_narrow_read_the_variant_requires():
    config = load_rig(RIG)
    assert config.to_profile().supports_command("get_narrow")
    assert "narrow" in config.to_profile().capabilities


def test_ft991a_declares_the_hamlib_ft991_model_id():
    # Hamlib groups the FT-991A under RIG_MODEL_FT991 = 1035
    # (yaesu/ft991.c). Since MOR-6242 a profile without the field loads
    # None and rigctld dump_state reports Hamlib's Dummy model (1) for it —
    # without this declaration the FT-991A would announce itself as Dummy.
    config = load_rig(RIG)
    assert config.hamlib_model_id == 1035
    assert config.to_profile().hamlib_model_id == 1035


def test_ft991a_reports_its_hamlib_model_through_dump_state():
    # MOR-4433 P2: rigctld dump_state substitutes line 1 from the radio's
    # TOML id (closes #441). The FT-991A reports 1035 (RIG_MODEL_FT991);
    # the FTX-1 reports 1051 (RIG_MODEL_FTX1) — its TOML wrongly declared
    # 2028 (the Kenwood TS-480) until MOR-6242. The id reaches YaesuRouting
    # as a typed constructor argument from the radio (MOR-6242 review).
    from rigplane.rigctld.routing import YaesuRouting

    ft991a = YaesuCatRadio("/dev/null", profile=load_rig(RIG))
    assert ft991a.hamlib_model_id == 1035
    routing = YaesuRouting(ft991a, 100.0, hamlib_model_id=ft991a.hamlib_model_id)
    assert routing.dump_state()[1] == "1035"
    ftx1 = YaesuCatRadio("/dev/null", profile=load_rig(ROOT / "rigs/ftx1.toml"))
    assert ftx1.hamlib_model_id == 1051
    routing = YaesuRouting(ftx1, 100.0, hamlib_model_id=ftx1.hamlib_model_id)
    assert routing.dump_state()[1] == "1051"


def test_dump_state_reports_hamlib_dummy_when_the_profile_omits_the_id():
    # MOR-6242 review: a real RigConfig parsed from a shipped TOML with only
    # the id omitted loads ``hamlib_model_id=None``, and dump_state reports
    # Hamlib's Dummy model (1) — never an invented or drifted number.
    from dataclasses import replace

    from rigplane.rigctld.routing import YaesuRouting

    config = replace(load_rig(RIG), hamlib_model_id=None)
    radio = YaesuCatRadio("/dev/null", profile=config)
    assert radio.hamlib_model_id is None
    routing = YaesuRouting(radio, 100.0, hamlib_model_id=radio.hamlib_model_id)
    assert routing.dump_state()[1] == "1"


def test_ft991a_polls_tx_target_through_ft_tx_func():
    # MOR-4433 PR1: the v1 "no TX-function read verb" note was wrong. The
    # FT; read answers the TX VFO (manual p.10: read P2 0 = VFO-A TX,
    # 1 = VFO-B TX; Hamlib newcat_get_tx_vfo), so the profile declares
    # get_tx_func/set_tx_func and polls global.tx_state.tx_target.
    acquisition = load_rig(RIG).to_profile().state_acquisition
    assert acquisition is not None
    assert FieldPath.global_("tx_state", "tx_target") in acquisition.pollable_paths()


def test_ft991a_tx_func_map_names_main_ab_slots():
    # Profile-declared answer -> (receiver, slot) map and write map. The
    # loader validates both (answers covered, receivers fit the ab scheme).
    config = load_rig(RIG)
    assert config.tx_func is not None
    assert config.tx_func.read_map == {
        "0": TxFuncTarget(receiver="MAIN", slot="A"),
        "1": TxFuncTarget(receiver="MAIN", slot="B"),
    }
    assert config.tx_func.write_map == {0: "2", 1: "3"}
    assert config.to_profile().tx_func == config.tx_func


@pytest.mark.asyncio
async def test_ft991a_tx_func_wire_bytes(radio):
    # Read answers FT0/FT1 parse to 0/1; sets write FT2;/FT3; (manual p.10:
    # set P1 2 = VFO-A TX, 3 = VFO-B TX; Hamlib adds +2 for is_ft991).
    radio._transport.query = AsyncMock(side_effect=["FT0", "FT1"])
    assert await radio.get_tx_func() == 0
    assert await radio.get_tx_func() == 1
    await radio.set_tx_func(0)
    await radio.set_tx_func(1)
    assert [c.args[0] for c in radio._transport.write.call_args_list] == [
        "FT2;",
        "FT3;",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ft", "freq_response", "freq_command", "slot", "frequency"),
    [
        ("FT0", "FA014074000", "FA;", "A", 14_074_000),
        ("FT1", "FB007074000", "FB;", "B", 7_074_000),
    ],
)
async def test_ft991a_tx_target_names_main_ab_slots(
    ft, freq_response, freq_command, slot, frequency
):
    # FT0 -> TX on MAIN/A (freq from FA), FT1 -> TX on MAIN/B (freq from
    # FB), through the producer's real parser (not a hand-rolled fake).
    radio = YaesuCatRadio("/dev/null", profile=load_rig(RIG))
    radio._transport._connected = True
    radio._transport.query = AsyncMock(side_effect=[ft, freq_response, ft])
    target = await YaesuObservationAdapter.from_radio(radio)._read_tx_target()
    assert target == KnownTxTarget(receiver="MAIN", slot=slot, frequency_hz=frequency)
    assert radio._transport.query.await_args_list == [
        call("FT;"),
        call(freq_command),
        call("FT;"),
    ]


@pytest.mark.asyncio
async def test_ft991a_tx_source_zero_is_noop_and_split_survives(radio):
    # Single-transceiver profile: selecting transmitter 0 is a no-op
    # (TransceiverBankCapable contract) — in particular it must not send
    # FT2;, which would drop split and move TX to VFO-A. Split enabled
    # first still reads back on afterwards, and the getter reports 0
    # without touching the wire.
    await radio.set_split(True)
    await radio.set_tx_source(0)
    assert [c.args[0] for c in radio._transport.write.call_args_list] == ["FT3;"]
    assert await radio.get_tx_source() == 0
    radio._transport.query.assert_not_called()
    radio._transport.query = AsyncMock(return_value="FT1")
    assert await radio.read_split() is True
    assert radio._transport.query.call_args_list == [call("FT;")]


@pytest.mark.asyncio
@pytest.mark.parametrize("xcvr", [1, 2, -1])
async def test_ft991a_tx_source_rejects_outside_the_single_bank(radio, xcvr):
    # The declared bank holds one transmitter: anything but 0 is rejected
    # before any wire traffic. Index 1 used to send FT3; — addressing a
    # nonexistent second transmitter while dropping split.
    with pytest.raises(ValueError, match="transceiver_count=1"):
        await radio.set_tx_source(xcvr)
    radio._transport.write.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("which", [0, "main", "MAIN"])
async def test_ft991a_select_receiver_zero_is_noop(radio, which):
    # Single-receiver profile: selecting receiver 0 is a no-op with no
    # wire traffic (ReceiverBankCapable contract); anything else is out
    # of the declared bank.
    await radio.select_receiver(which)
    assert await radio.get_active_receiver() == 0
    radio._transport.write.assert_not_called()
    radio._transport.query.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("which", [1, 2, -1, "sub"])
async def test_ft991a_select_receiver_rejects_outside_the_single_bank(radio, which):
    with pytest.raises(ValueError):
        await radio.select_receiver(which)
    radio._transport.write.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("pair", [(0, 0), (0, 1), (1, 0)])
async def test_ft991a_cross_band_split_refuses_on_one_transceiver(radio, pair):
    # Cross-band split needs two distinct transceivers; a count-1
    # profile refuses every combination before any wire traffic. The
    # bank API has no web or rigctld entry point, so the radio object
    # is the public surface pinned here.
    with pytest.raises(ValueError):
        await radio.set_cross_band_split(*pair)
    radio._transport.write.assert_not_called()


@pytest.mark.asyncio
async def test_rigctld_split_routes_through_the_vfo_level_api(radio):
    # The rigctld surface for split (get/set SPLIT) reaches the radio
    # through the VFO-level split API — never through the
    # transmitter-bank API: FT3;/FT2; on the wire, FT1/FT0 answers.
    from rigplane.rigctld.routing import YaesuRouting

    routing = YaesuRouting(radio, 100.0, hamlib_model_id=radio.hamlib_model_id)
    assert (await routing.set_func("SPLIT", True)).ok
    assert (await routing.set_func("SPLIT", False)).ok
    assert [c.args[0] for c in radio._transport.write.call_args_list] == [
        "FT3;",
        "FT2;",
    ]
    radio._transport.query = AsyncMock(side_effect=["FT1", "FT0"])
    assert (await routing.get_func("SPLIT")).values == ["1"]
    assert (await routing.get_func("SPLIT")).values == ["0"]


@pytest.mark.asyncio
async def test_absent_tx_func_command_is_unsupported():
    # No get_tx_func on the profile (command deleted to simulate an absent
    # verb) makes _query raise CommandError. The adapter must report
    # unsupported, not raise.
    radio = YaesuCatRadio("/dev/null", profile=load_rig(RIG))
    del radio._config.commands["get_tx_func"]
    radio._transport._connected = True
    radio._transport.query = AsyncMock()
    target = await YaesuObservationAdapter.from_radio(radio)._read_tx_target()
    assert target == UnknownTxTarget(reason="unsupported")


@pytest.mark.asyncio
async def test_refused_ft_read_does_not_abort_the_medium_poll(radio):
    # The radio refuses the FT; read with ?; (a state, not a link fault):
    # the medium poll still publishes freq, mode and PTT, with tx_target
    # unknown instead of the whole batch discarded.
    answers = {
        "FA;": "FA014074000",
        "MD0;": "MD02",
        "TX;": "TX0",
        "SH0;": "SH014",
        "NA0;": "NA00",
        "BC0;": "BC00",
    }

    async def query(command, **kwargs):
        if command == "FT;":
            raise CatCommandRejected("?;")
        return answers.get(command, "?;")

    radio._transport.query = query
    observations = await YaesuObservationAdapter.from_radio(radio).poll_medium()
    by_path = {str(item.path): item for item in observations}
    # Gate P2 (MOR-4433): a refused DECLARED source is not-observed, never
    # unsupported (reserved for a source the profile does not declare).
    assert by_path["global.tx_state.tx_target"].value == UnknownTxTarget(
        reason="not-observed"
    )
    assert by_path["receiver.main.active.freq_mode.freq_hz"].value == 14_074_000
    assert "global.tx_state.ptt" in by_path


@pytest.mark.asyncio
async def test_ft991a_split_tx_freq_set_writes_fb(radio):
    # Split TX frequency on the single-receiver ab scheme is the FB slot:
    # the shared relative-VFO write path drives it (write + FB readback)
    # with no VS/FR/ST traffic.
    radio._transport.query = AsyncMock(return_value="FB007074000")
    assert (
        await radio.write_relative_vfo_frequency(7_074_000, selected=False) == 7_074_000
    )
    assert radio._transport.write.call_args[0][0] == "FB007074000;"


@pytest.mark.asyncio
async def test_ft991a_split_tx_mode_access_refuses(radio):
    # VFO-B mode is not readable or writable with declared commands (no
    # MD1 verb; OI is undeclared): both refuse instead of guessing.
    async def query(command, **kwargs):
        if command == "FB;":
            return "FB007074000"
        raise CommandError(f"unexpected command {command}")

    radio._transport.query = query
    with pytest.raises(CommandError):
        await radio.read_relative_vfo(selected=False)
    with pytest.raises(CommandError):
        await radio.write_relative_vfo_mode(1, selected=False)


@pytest.mark.asyncio
async def test_ft991a_tx_func_roundtrip_over_cat_sim(monkeypatch):
    # The simulator serves FT with the same contract (FT0/FT1 answers,
    # FT2/FT3 sets); the producer's real parser consumes the fake.
    fake = YaesuCatSerialFake.from_profile(ROOT, SIM_PROFILE, rig_path=RIG)

    async def open_port(*args, **kwargs):
        return await fake.open_serial_connection()

    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.open_serial_port", open_port
    )
    radio = YaesuCatRadio("/dev/fixture", profile=load_rig(RIG))
    await radio._transport.connect()
    try:
        assert await radio.get_tx_func() == 0
        # Absolute FA/FB registers keep their letters across split changes.
        assert fake.model.handle("FB007074000;") is None
        await radio.set_tx_func(1)
        assert await radio.get_tx_func() == 1
        assert await radio.get_split() is True
        adapter = YaesuObservationAdapter.from_radio(radio)
        assert await adapter._read_tx_target() == KnownTxTarget(
            receiver="MAIN", slot="B", frequency_hz=7_074_000
        )
        await radio.set_tx_func(0)
        assert await radio.get_split() is False
        target = await adapter._read_tx_target()
        assert target == KnownTxTarget(
            receiver="MAIN", slot="A", frequency_hz=14_074_000
        )
    finally:
        await radio._transport.close()


def _mutated_991a_toml(tmp_path, old, new):
    # Sibling data files (CTCSS catalog) resolve next to the TOML, so the
    # copy carries them along.
    text = RIG.read_text(encoding="utf-8")
    assert old in text
    path = tmp_path / "ft991a.toml"
    path.write_text(text.replace(old, new), encoding="utf-8")
    for sibling in ("_ctcss_tables_v1.toml",):
        (tmp_path / sibling).write_bytes((RIG.parent / sibling).read_bytes())
    return path


def test_tx_func_map_rejects_receiver_mismatch_for_scheme(tmp_path):
    # "SUB" is not a valid receiver for the ab scheme: the loader refuses.
    path = _mutated_991a_toml(
        tmp_path,
        'read_map = { "0" = "MAIN:A", "1" = "MAIN:B" }',
        'read_map = { "0" = "MAIN:A", "1" = "SUB" }',
    )
    with pytest.raises(RigLoadError, match="tx_func"):
        load_rig(path)


def test_tx_func_map_requires_both_answers(tmp_path):
    # Every FT answer the backend reads (0 and 1) must be covered.
    path = _mutated_991a_toml(
        tmp_path,
        'read_map = { "0" = "MAIN:A", "1" = "MAIN:B" }',
        'read_map = { "0" = "MAIN:A" }',
    )
    with pytest.raises(RigLoadError, match="tx_func"):
        load_rig(path)


def test_tx_func_commands_require_the_map_and_vice_versa(tmp_path):
    # get/set_tx_func without [vfo.tx_func] is a load error, and so is a
    # map with neither command declared (no orphans either way).
    text = RIG.read_text(encoding="utf-8")
    block_start = text.index("\n[vfo.tx_func]\n")
    block_end = text.index("\n[attenuator]")
    without_table = text[:block_start] + text[block_end:]
    path = tmp_path / "ft991a.toml"
    path.write_text(without_table, encoding="utf-8")
    for sibling in ("_ctcss_tables_v1.toml",):
        (tmp_path / sibling).write_bytes((RIG.parent / sibling).read_bytes())
    with pytest.raises(RigLoadError, match="tx_func"):
        load_rig(path)
    without_commands = text.replace("get_tx_func    = ", "# gone = ").replace(
        "set_tx_func    = ", "# gone = "
    )
    path.write_text(without_commands, encoding="utf-8")
    with pytest.raises(RigLoadError, match="tx_func"):
        load_rig(path)


def test_ft991a_omits_nb_nr_tuner_and_sub_mode():
    # MOR-4433 v1 omissions: NB/NR need a shared switch-read mechanism,
    # the AC tuner encoding needs typed native-state data, and the MD
    # selector is fixed at 0 (manual PDF p.12). Nothing may expect them.
    profile = load_rig(RIG).to_profile()
    for capability in ("nb", "nr", "tuner"):
        assert capability not in profile.capabilities
    for command in (
        "set_nb",
        "set_nr",
        "get_nb_level",
        "set_nb_level",
        "get_nr_level",
        "set_nr_level",
        "get_tuner",
        "set_tuner",
        "get_tuner_status",
        "set_tuner_status",
        "get_mode_sub",
        "set_mode_sub",
    ):
        assert not profile.supports_command(command), command


@pytest.mark.asyncio
async def test_sub_mode_read_refuses_on_the_single_receiver(radio):
    # The ordinary single-receiver path (receiver 0) is unaffected; only
    # the sub-receiver form refuses (the command is undeclared, so the
    # backend raises before any wire traffic).
    radio._transport.query = AsyncMock(side_effect=["MD02"])
    mode, _ = await radio.get_mode(0)
    assert mode == "USB"
    assert radio._transport.query.call_count == 1
    with pytest.raises(CommandError, match="get_mode_sub"):
        await radio.get_mode(1)
    assert radio._transport.query.call_count == 1


# ---------------------------------------------------------------------------
# Wire: CAT double mirroring the PR-A fixture contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_split_uses_ft_write_and_answer_maps(radio):
    await radio.set_split(True)
    await radio.set_split(False)
    assert [c.args[0] for c in radio._transport.write.call_args_list] == [
        "FT3;",
        "FT2;",
    ]
    radio._transport.query.side_effect = ["FT1", "FT0"]
    assert await radio.read_split() is True
    assert await radio.get_split() is False
    assert radio.receiver_count == radio.transceiver_count == 1


@pytest.mark.asyncio
async def test_direct_vfo_commands_and_absent_selection(radio):
    await radio.swap_vfo_ab()
    await radio.vfo_a_to_b()
    await radio.vfo_b_to_a()
    assert [c.args[0] for c in radio._transport.write.call_args_list] == [
        "SV;",
        "AB;",
        "BA;",
    ]
    for operation in (
        radio.get_vfo_slot(),
        radio.set_vfo_slot("B"),
        radio.get_vfo_select(),
        radio.set_vfo_select(1),
    ):
        with pytest.raises(NotImplementedError):
            await operation
    assert await radio.get_active_receiver() == 0
    assert not radio.supports_command("get_vfo_select")
    assert not radio.supports_command("get_vfo_slot")


@pytest.mark.asyncio
async def test_poller_sends_no_vs_fr_st(radio):
    wire: list[str] = []

    async def query(command, **kwargs):
        wire.append(command)
        return {"FT;": "FT0"}.get(command, "?")

    radio._transport.query = query
    await YaesuCatPoller(radio)._poll_slow()
    assert "VS;" not in wire
    assert "FR;" not in wire
    assert "ST;" not in wire


@pytest.mark.asyncio
async def test_single_value_rm_and_headless_pc(radio):
    # Manual PDF p.16: the RM answer is P1 plus three P2 digits (0-255), so
    # COMP (P1 3) reading 3 arrives as "RM3003" (the transport strips ";").
    radio._transport.query.side_effect = ["RM3003"]
    assert await radio.read_comp_meter() == 3
    # The headless PC answer likewise arrives without ";".
    radio._transport.query.side_effect = ["PC075"]
    assert await radio.read_power() == (0, 75)


@pytest.mark.asyncio
async def test_width_maps_narrow_and_wide_tables_by_na_state(radio):
    # MD02 reads USB, whose rule declares the narrow variant, so the NA
    # state selects the SH table AND its code base (MOR-4433: narrow base
    # 01, wide base 09). SH code 00 is the mode-dependent "(Default)"
    # (manual PDF p.17) and carries no Hz by design -- real codes go here:
    # code 07 is 1500 Hz narrow, code 14 is 2400 Hz wide. The wire carries
    # two-digit codes (manual SH table, PDF p.17): SH007;/SH014;.
    radio._transport.query = AsyncMock(side_effect=["MD02", "SH007", "NA01"])
    assert await radio.get_filter_width() == 1500
    radio._transport.query = AsyncMock(side_effect=["MD02", "SH014", "NA00"])
    assert await radio.get_filter_width() == 2400


@pytest.mark.asyncio
async def test_set_filter_width_uses_the_active_table_base(radio):
    # USB wide 2400 Hz is table index 5 from base 09 -> SH014;, not SH06;
    radio._transport.query = AsyncMock(side_effect=["MD02", "NA00"])
    await radio.set_filter_width(2400)
    assert radio._transport.write.call_args_list == [call("SH014;")]
    # USB narrow 1500 Hz is table index 6 from base 01 -> SH07;.
    radio._transport.query = AsyncMock(side_effect=["MD02", "NA01"])
    radio._transport.write.reset_mock()
    await radio.set_filter_width(1500)
    assert radio._transport.write.call_args_list == [call("SH007;")]


@pytest.mark.asyncio
async def test_shared_boundary_code_reads_1800_hz_in_both_states(radio):
    # Manual PDF p.17: code 09 is 1800 Hz in BOTH SSB states (narrow
    # index 8 from base 01, wide index 0 from base 09).
    radio._transport.query = AsyncMock(side_effect=["MD02", "SH009", "NA01"])
    assert await radio.get_filter_width() == 1800
    radio._transport.query = AsyncMock(side_effect=["MD02", "SH009", "NA00"])
    assert await radio.get_filter_width() == 1800


@pytest.mark.asyncio
async def test_cw_wide_table_counts_from_code_10(radio):
    # MD03 reads CW-U: CW wide 2400 Hz is table index 6 from base 10 -> SH16;.
    radio._transport.query = AsyncMock(side_effect=["MD03", "NA00"])
    await radio.set_filter_width(2400, receiver=0)
    assert radio._transport.write.call_args_list == [call("SH016;")]
    radio._transport.query = AsyncMock(side_effect=["MD03", "SH016", "NA00"])
    assert await radio.get_filter_width() == 2400


@pytest.mark.asyncio
async def test_narrow_only_code_in_wide_state_reads_no_hz(radio):
    # SH03 is a narrow-table code; in the wide state (base 09) it is
    # outside the active table: (None, False), as for any out-of-table code.
    radio._transport.query = AsyncMock(side_effect=["MD02", "SH003", "NA00"])
    reading = await radio.read_filter_width_reading()
    assert reading.hz is None
    assert reading.radio_default is False


@pytest.mark.asyncio
async def test_sh_literal_frames_match_the_manual_table(radio):
    # Manual PDF p.17: SSB wide 2400 Hz is code 14, answered and written
    # as SH014; -- the extra digit of the old three-digit shape (SH0014;)
    # is rejected by the parse template.
    radio._transport.query = AsyncMock(side_effect=["MD02", "SH014", "NA00"])
    reading = await radio.read_filter_width_reading()
    assert (reading.hz, reading.radio_default) == (2400, False)
    radio._transport.write.reset_mock()
    radio._transport.query = AsyncMock(side_effect=["MD02", "SH0014", "NA00"])
    with pytest.raises(CatParseError):
        await radio.get_filter_width()


@pytest.mark.asyncio
async def test_sh_reset_code_00_reads_radio_default_and_writes_two_digits(
    radio,
):
    # Manual PDF p.17: code 00 is the mode-dependent "(Default)". The
    # reset command writes SH000;; a read of SH000; reports the default.
    await radio.reset_filter_width()
    assert radio._transport.write.call_args_list == [call("SH000;")]
    radio._transport.query = AsyncMock(side_effect=["MD02", "SH000", "NA00"])
    reading = await radio.read_filter_width_reading()
    assert reading.hz is None
    assert reading.radio_default is True


@pytest.mark.asyncio
async def test_if_shift_literal_frames_match_the_manual_table(radio):
    # Manual PDF p.11: one fixed P1 digit, the sign and four offset
    # digits -- IS0+0200; for +200 Hz. The old two-zero shape
    # (IS00+0200;) is rejected by the parse template.
    radio._transport.query = AsyncMock(side_effect=["IS0+0200"])
    assert await radio.get_if_shift() == 200
    await radio.set_if_shift(200)
    assert radio._transport.write.call_args_list == [call("IS0+0200;")]
    radio._transport.write.reset_mock()
    radio._transport.query = AsyncMock(side_effect=["IS0-0200"])
    assert await radio.get_if_shift() == -200
    await radio.set_if_shift(-200)
    assert radio._transport.write.call_args_list == [call("IS0-0200;")]
    radio._transport.query = AsyncMock(side_effect=["IS00+0200"])
    with pytest.raises(CatParseError):
        await radio.get_if_shift()


@pytest.mark.asyncio
async def test_mode_without_a_table_refuses_like_ftx1_c4fm(radio):
    radio._transport.query = AsyncMock(side_effect=["MD04", "MD0E"])
    with pytest.raises(CommandError, match="without a width table"):
        await radio.set_filter_width(9000)
    with pytest.raises(CommandError, match="without a width table"):
        await radio.set_filter_width(500)


# ---------------------------------------------------------------------------
# Follow-up A: equalize is the declared A->B copy
# ---------------------------------------------------------------------------


def test_ft991a_and_fixture_admit_equalize_via_vfo_a_to_b():
    for path in (RIG, FIXTURE):
        profile = load_rig(path).to_profile()
        assert profile.supports_vfo_command("vfo_swap")
        assert profile.supports_vfo_command("vfo_equalize")
    radio = YaesuCatRadio("/dev/null", profile=load_rig(RIG))
    assert projected_vfo_capability_tags(radio, None) == {
        "vfo_swap",
        "vfo_equalize",
    }


@pytest.mark.asyncio
async def test_equalize_writes_ab(radio):
    # Unit-level wire fact; the API-to-outcome coverage (enqueue through
    # public state) lives in the HTTP + CAT-simulator harness in
    # tests/test_yaesu_split_vfo_profile.py, which keeps the real
    # handler, queue, dispatch and readback active.
    await radio.equalize_vfo_ab(0)
    assert radio._transport.write.call_args_list == [call("AB;")]


@pytest.mark.asyncio
async def test_equalize_still_refused_without_vfo_a_to_b(tmp_path):
    path = tmp_path / "no-copy.toml"
    # Drop both directional-copy declarations with their exact file text:
    # a whitespace-mismatched replace would silently keep the primitive
    # and the variant would still admit equalize.
    text = FIXTURE.read_text()
    text = text.replace('vfo_a_to_b = { cat = { write = "AB;" } }', "")
    text = text.replace('vfo_b_to_a = { cat = { write = "BA;" } }', "")
    path.write_text(text)
    config = load_rig(path)
    assert not config.to_profile().supports_vfo_command("vfo_equalize")
    radio = YaesuCatRadio("/dev/null", profile=config)
    with pytest.raises(NotImplementedError, match="vfo_a_to_b"):
        await radio.equalize_vfo_ab(0)
    handler = ControlHandler.__new__(ControlHandler)
    handler._radio = radio
    with pytest.raises(ValueError, match="not supported"):
        handler._enqueue_rc_frequency(
            "vfo_equalize", {}, SimpleNamespace(put=list.append), radio
        )
    poller = YaesuCatPoller(radio)
    poller._post_write_freq_mode_readback = AsyncMock()
    with pytest.raises(NotImplementedError, match="vfo_a_to_b"):
        await poller._execute_command(VfoEqualize())


@pytest.mark.parametrize(
    ("model", "swap", "equalize"),
    [
        ("IC-7300", True, True),
        ("FTX-1", True, True),
        ("FT-991A", True, True),
        ("TX-500", False, False),
        ("X6200", False, False),
    ],
)
def test_other_families_admission_unchanged(model, swap, equalize):
    profile = resolve_radio_profile(model=model)
    assert profile.supports_vfo_command("vfo_swap") is swap
    assert profile.supports_vfo_command("vfo_equalize") is equalize


# ---------------------------------------------------------------------------
# Follow-up B: narrow-aware admitted width and filter config projection
# ---------------------------------------------------------------------------


def _store_with_narrow(mode: str, narrow: bool, *, stale: bool = False):
    store = StateStore()
    store.apply(
        Observation(
            path=FieldPath.active("main", "freq_mode", "mode"),
            value=mode,
            source=SourceMetadata(source="yaesu_poll_response", provider="yaesu_cat"),
            timestamp_monotonic=0.0,
            max_age=5.0,
        )
    )
    store.apply(
        Observation(
            path=FieldPath.active("main", "operator_toggles", "narrow"),
            value=narrow,
            source=SourceMetadata(source="yaesu_poll_response", provider="yaesu_cat"),
            timestamp_monotonic=0.0,
            max_age=5.0,
        )
    )
    if stale:
        store.mark_stale_due(now=5.1)
    return store


def test_admitted_width_selects_table_by_narrow():
    profile = load_rig(RIG).to_profile()
    assert profile.admitted_filter_width("USB", 2400) == 2400
    assert profile.admitted_filter_width("USB", 2400, narrow=True) == 1800
    assert profile.admitted_filter_width("USB", 400, narrow=True) == 400
    assert profile.admitted_filter_width("FM", 9000, narrow=True) is None
    ftx1 = load_rig(ROOT / "rigs/ftx1.toml").to_profile()
    assert ftx1.admitted_filter_width("USB", 2400, narrow=True) == 2400


def test_serialized_filter_config_carries_the_ft991a_narrow_tables():
    # MOR-4433 on top of MOR-4434: the typed filter contract carries
    # ``narrowTable`` wherever a rule declares the variant (the narrow-cut
    # of the first FT-991A cut is gone), and only there. FTX-1 declares no
    # narrow variant: its projection stays byte-identical.
    profile = load_rig(RIG).to_profile()
    config = _serialize_filter_config(profile)
    assert config
    for mode, rule in config.items():
        declared = profile.resolve_filter_rule(mode)
        assert declared is not None, mode
        if declared.narrow_table:
            assert rule["narrowTable"] == list(declared.narrow_table), mode
        else:
            assert "narrowTable" not in rule, mode
    assert any("narrowTable" in rule for rule in config.values())
    ftx1 = _serialize_filter_config(load_rig(ROOT / "rigs/ftx1.toml").to_profile())
    assert ftx1
    for rule in ftx1.values():
        assert "narrowTable" not in rule


# ---------------------------------------------------------------------------
# Discovery + sim end to end
# ---------------------------------------------------------------------------


def test_discovery_maps_yaesu_ids():
    assert (
        _parse_yaesu_id_response("/dev/ttyUSB0", 38400, "ID0670").profile_id
        == "yaesu_ft991a"
    )
    assert (
        _parse_yaesu_id_response("/dev/ttyUSB0", 38400, "ID0840").profile_id
        == "yaesu_ftx1"
    )


@pytest.mark.asyncio
async def test_cli_model_selects_ft991a_profile_through_factory(monkeypatch):
    """MOR-4433: the documented entry points drive the FT-991A profile.

    ``rigplane --model FT-991A`` builds a ``YaesuCatBackendConfig``
    carrying the model (the CLI forwards it); the factory resolves it to
    ``yaesu_ft991a`` instead of the ``"ftx1"`` default, and the assembled
    radio completes the identity handshake with a fake FT-991A answering
    ``ID0670;``. Without a model the factory keeps the FTX-1 default,
    exactly as before.
    """
    from rigplane.backends.config import YaesuCatBackendConfig
    from rigplane.backends.factory import create_radio
    from rigplane.cli import _build_backend_config, _build_parser

    args = _build_parser().parse_args(
        ["--model", "FT-991A", "--serial-port", "/dev/fixture", "status"]
    )
    config = await _build_backend_config(args)
    assert isinstance(config, YaesuCatBackendConfig)
    assert config.model == "FT-991A"
    fake = YaesuCatSerialFake.from_profile(ROOT, SIM_PROFILE, rig_path=RIG)

    async def open_port(*args, **kwargs):
        return await fake.open_serial_connection()

    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.open_serial_port", open_port
    )
    radio = create_radio(config)
    assert radio._config.id == "yaesu_ft991a"
    await radio._transport.connect()
    try:
        assert await radio.get_id() == "0670"
    finally:
        await radio._transport.close()
    fallback = create_radio(YaesuCatBackendConfig(device="/dev/null"))
    assert fallback._config.id == "yaesu_ftx1"


@pytest.mark.asyncio
async def test_ft991a_split_swap_copy_and_width_roundtrip(monkeypatch):
    fake = YaesuCatSerialFake.from_profile(ROOT, SIM_PROFILE, rig_path=RIG)
    wire: list[str] = []
    handle = fake.model.handle_with_outcome

    def logged(line):
        wire.append(line)
        return handle(line)

    monkeypatch.setattr(fake.model, "handle_with_outcome", logged)

    async def open_port(*args, **kwargs):
        return await fake.open_serial_connection()

    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.open_serial_port", open_port
    )
    radio = YaesuCatRadio("/dev/fixture", profile=load_rig(RIG))
    await radio._transport.connect()
    try:
        for enabled in (True, False):
            await radio.set_split(enabled)
            assert await radio.get_split() is enabled
        await radio.set_freq(14_074_000)
        await radio.set_freq(14_080_000, receiver=1)
        await radio.swap_vfo_ab()
        assert await radio.get_freq() == 14_080_000
        assert await radio.get_freq(1) == 14_074_000
        await radio.vfo_a_to_b()
        assert await radio.get_freq(1) == 14_080_000
        await radio.set_freq(14_090_000, receiver=1)
        await radio.vfo_b_to_a()
        assert await radio.get_freq() == 14_090_000
        await radio.equalize_vfo_ab(0)
        assert await radio.get_freq(1) == 14_090_000
        await radio.set_mode("USB")
        await radio.set_narrow(False)
        await radio.set_filter_width(1800)
        assert await radio.get_filter_width() == 1800
        await radio.set_narrow(True)
        # The stored SH code is unchanged; the narrow table re-maps it:
        # code 09 is 1800 Hz wide AND narrow (manual PDF p.17), so the
        # width stays 1800 across the state flip.
        assert await radio.get_filter_width() == 1800
        await radio.set_filter_width(400)
        assert await radio.get_filter_width() == 400
        await radio.set_narrow(False)
        # SH02 from base 09 is outside the wide table: no Hz, as for any
        # out-of-table code.
        assert await radio.get_filter_width() is None
        await YaesuCatPoller(radio)._poll_slow()
        assert not any(cmd.startswith(("VS", "FR", "ST")) for cmd in wire)
        assert fake.model.handle("ID;") == "ID0670;"
        for command in ("VS;", "FR;", "ST;"):
            assert fake.model.handle(command) == "?;"
    finally:
        await radio._transport.close()


def test_factory_forwards_the_model_in_both_yaesu_branches():
    """MOR-4433: explicit model resolves its own profile; no model keeps FTX-1."""
    from rigplane.backends.config import SerialBackendConfig, YaesuCatBackendConfig
    from rigplane.backends.factory import create_radio

    cases = (
        (YaesuCatBackendConfig(device="/dev/null", model="FTX-1"), "yaesu_ftx1"),
        (YaesuCatBackendConfig(device="/dev/null", model="FT-991A"), "yaesu_ft991a"),
        (YaesuCatBackendConfig(device="/dev/null"), "yaesu_ftx1"),
        (SerialBackendConfig(device="/dev/null", model="FTX-1"), "yaesu_ftx1"),
        (SerialBackendConfig(device="/dev/null", model="FT-991A"), "yaesu_ft991a"),
        # Yaesu models routed to the CAT backend without a shipped profile
        # keep the pre-MOR-4433 FTX-1 default (no new failure for them).
        (SerialBackendConfig(device="/dev/null", model="FT-710"), "yaesu_ftx1"),
        (SerialBackendConfig(device="/dev/null", model="FTDX10"), "yaesu_ftx1"),
    )
    for config, profile_id in cases:
        assert create_radio(config)._config.id == profile_id


async def _serve_ft991a_over_http(monkeypatch):
    """Serve the real FT-991A profile over HTTP on the CAT simulator.

    Unlike ``_serve_fixture_over_http`` in
    ``tests/test_yaesu_split_vfo_profile.py`` (which appends a patched
    ``[state_acquisition]`` section to a profile that declares none), the
    committed ``rigs/ft991a.toml`` already carries its own acquisition
    policy, so the radio and the fake both load it unmodified: the
    mode/narrow/width polling below is the profile's own contract.

    Returns ``(radio, wire, host, port, server)`` with the server started;
    the caller stops the server and closes the transport. One thin
    wrapper over the reusable ``tests/support/yaesu_ft991a_http.py``
    harness so this module keeps its tuple shape.
    """
    station = await serve_ft991a_over_http(monkeypatch)
    assert station.server is not None
    return station.radio, station.wire, station.host, station.port, station.server


@pytest.mark.realtime(
    reason="real HTTP socket and the production backend poller/readback path"
)
@pytest.mark.asyncio
async def test_narrow_width_end_to_end_over_http_with_cat_sim(monkeypatch):
    """MOR-4433 PR2 P1-2: NARROW + width through the real local HTTP API.

    The real ``WebServer`` serves a real-profiled ``YaesuCatRadio`` (the
    committed ``rigs/ft991a.toml``, not a patched variant) on the CAT
    simulator: the suite posts ``set_filter_width`` / ``set_narrow`` to
    ``/api/v1/commands`` over a real socket (real handler, real queue,
    real backend-poller dispatch, real post-write readback) and asserts
    the admitted widths and ``main.filterWidth`` through the user-visible
    ``/api/v1/state``.

    Wide state admits the wide table (SSB 2400 Hz, wire ``SH014;``); with
    NARROW on the same band admits through the narrow table (SSB 1800 Hz,
    wire ``SH009;``) and publishes through the profile's own polling
    policy. A narrow-only width (400 Hz) submitted in the wide state
    admits the nearest wide entry (1800 Hz) and never reads back as
    400 Hz. Restoring the FTX-1-style narrow-state width exclusion the
    profile dropped would leave ``filterWidth`` stuck at the wide value
    once NARROW is on, so the narrow assertion fails.
    """
    radio, wire, host, port, server = await _serve_ft991a_over_http(monkeypatch)
    try:
        # Mode and narrow are freshly observed before the first
        # submission: the admission hint maps through live state.
        await _wait_for_state(host, port, "mode", "USB")
        await _wait_for_state(host, port, "narrow", False)

        # Wide state: SSB 2400 Hz is on the wide table (manual PDF p.17:
        # code 14 -> SH014;).
        body = await _http_post_command(host, port, "set_filter_width", {"width": 2400})
        assert body["result"]["admitted_width"] == 2400
        await _wait_for_state(host, port, "filterWidth", 2400)
        assert "SH014;" in wire

        # NARROW on: the stored wide code 14 sits outside the narrow
        # table (codes 01-09), so the narrow write below is what
        # publishes the next width.
        await _http_post_command(host, port, "set_narrow", {"on": True})
        assert "NA01;" in wire
        await _wait_for_state(host, port, "narrow", True)

        # Narrow state: 1800 Hz admits through the narrow table (manual
        # PDF p.17: code 09 -> SH009;) and publishes through the
        # profile's own polling policy -- no patched copy involved. The
        # 2400 -> 1800 transition proves the narrow-state read is live:
        # with the old narrow-state exclusion restored, filterWidth
        # would stay stuck at 2400 and this wait would time out.
        body = await _http_post_command(host, port, "set_filter_width", {"width": 1800})
        assert body["result"]["admitted_width"] == 1800
        await _wait_for_state(host, port, "filterWidth", 1800)
        assert "SH009;" in wire

        # Back to wide with a distinct width first, so the narrow-only
        # check below proves a live roundtrip rather than a stale value.
        await _http_post_command(host, port, "set_narrow", {"on": False})
        await _wait_for_state(host, port, "narrow", False)
        body = await _http_post_command(host, port, "set_filter_width", {"width": 2400})
        assert body["result"]["admitted_width"] == 2400
        await _wait_for_state(host, port, "filterWidth", 2400)

        # Wide state: a narrow-only width (400 Hz) admits the nearest
        # wide entry and must not read back as 400 Hz.
        body = await _http_post_command(host, port, "set_filter_width", {"width": 400})
        assert body["result"]["admitted_width"] == 1800
        await _wait_for_state(host, port, "filterWidth", 1800)
    finally:
        await server.stop()
        await radio._transport.close()


@pytest.mark.realtime(
    reason="real HTTP socket and the production backend poller/readback path"
)
@pytest.mark.asyncio
async def test_tx_target_end_to_end_over_http_with_cat_sim(monkeypatch):
    """MOR-4433 PR1 P1-2: TX-target publication through the real local HTTP API.

    VFO A and B sit on distinct frequencies; split toggles through POST
    ``/api/v1/commands``; GET ``/api/v1/state`` publishes the global TX
    target ``MAIN/A`` (split off) and ``MAIN/B`` (split on) with the
    matching frequencies. Real handler, real queue, real backend-poller
    dispatch, real store and projection throughout — losing the A/B slot
    or the frequency between polling and public-state delivery fails
    this test. Against the pre-fix hard-coded 0/1 -> MAIN/SUB mapping
    this publishes ``MAIN``/``SUB`` with no slot, so the waits time out.
    """
    station = await serve_ft991a_over_http(monkeypatch)
    try:
        host, port = station.host, station.port
        await station.radio.set_freq(14_074_000)
        await station.radio.set_freq(7_074_000, receiver=1)
        want_a = {
            "status": "known",
            "receiver": "MAIN",
            "slot": "A",
            "frequencyHz": 14_074_000,
        }
        want_b = {
            "status": "known",
            "receiver": "MAIN",
            "slot": "B",
            "frequencyHz": 7_074_000,
        }

        # The observation path is live before split is touched: TX rides
        # VFO-A while split is off.
        assert await ft991a_wait_for_state_value(host, port, "txTarget", want_a)

        await ft991a_post_command(host, port, "set_split", {"on": True})
        assert "FT3;" in station.wire

        # Split on: TX rides VFO-B at its own frequency.
        assert await ft991a_wait_for_state_value(host, port, "txTarget", want_b)

        await ft991a_post_command(host, port, "set_split", {"on": False})
        assert "FT2;" in station.wire

        # Split off again: TX is back on VFO-A.
        assert await ft991a_wait_for_state_value(host, port, "txTarget", want_a)
    finally:
        await station.aclose()


@pytest.mark.realtime(
    reason="real HTTP socket and the production backend poller/readback path"
)
@pytest.mark.asyncio
async def test_cross_band_split_tx_target_end_to_end_over_http(monkeypatch):
    """MOR-4433: cross-band split TX-target seam through the real local HTTP API.

    VFO-A sits on 40m (7.074 MHz) and VFO-B on 2m (145.000 MHz): split ON
    publishes the global TX target ``MAIN/B`` at 145 MHz, split OFF publishes
    ``MAIN/A`` at 7.074 MHz, each through the real handler, queue,
    backend-poller dispatch, store and projection. The wire log records our
    side of it: ``set_freq`` on VFO-B writes ``FB145000000;``, split writes
    ``FT3;``, and the TX-slot frequency write (``write_relative_vfo_frequency``
    with selected=False -- the ``set_split_freq`` backend -- writes ``FB`` on
    the single-receiver ab scheme) lands after ``FT3;``.

    What the public endpoints report TODAY (asserted, not invented): the power
    range is the profile scalar (``[power].max_watts = 100`` -> ``maxPowerW``
    100 in info/capabilities); the tuner capability is absent (no ``tuner``
    tag, ``hasTuner`` false in info, ``tuner`` not in the capabilities list).

    Band-change note: our code does nothing special when VFO-A changes band
    while split is on -- set_freq writes only FA/FB and set_split only
    FT2;/FT3;, with no automatic FT2;BS..;FA..;FT3 sequence of the kind
    Hamlib newcat.c:1356-1362 performs (cf. Hamlib ft991.c:419-521 for split
    freq) -- UNVERIFIED without hardware, so deliberately not implemented.
    """
    station = await serve_ft991a_over_http(monkeypatch)
    try:
        host, port = station.host, station.port
        await station.radio.set_freq(7_074_000)
        await station.radio.set_freq(145_000_000, receiver=1)
        want_a = {
            "status": "known",
            "receiver": "MAIN",
            "slot": "A",
            "frequencyHz": 7_074_000,
        }
        want_b = {
            "status": "known",
            "receiver": "MAIN",
            "slot": "B",
            "frequencyHz": 145_000_000,
        }

        # The observation path is live before split is touched: TX rides
        # VFO-A while split is off. The VFO-B tune above already went out
        # as the FB frame (the set_freq-on-VFO-B leg across bands).
        assert await ft991a_wait_for_state_value(host, port, "txTarget", want_a)
        assert "FB145000000;" in station.wire

        station.wire.clear()
        await ft991a_post_command(host, port, "set_split", {"on": True})
        assert "FT3;" in station.wire

        # Split on: TX rides VFO-B on 2m.
        assert await ft991a_wait_for_state_value(host, port, "txTarget", want_b)

        # TX-slot frequency leg across bands: the set_split_freq backend
        # (write_relative_vfo_frequency with selected=False) writes the FB
        # frame. Driven at the radio level: the HTTP set_split_freq
        # descriptor is not admitted on this profile today (409
        # unsupported_command -- admission needs vfo_readback
        # selected_unselected, the profile declares absolute), so this is
        # the same FB frame without the HTTP gate.
        await station.radio.write_relative_vfo_frequency(145_000_000, selected=False)
        assert "FB145000000;" in station.wire
        ft3_at = station.wire.index("FT3;")
        fb_at = station.wire.index("FB145000000;")
        assert ft3_at < fb_at

        # Power range and tuner availability TODAY, from the public
        # endpoints: scalar max, no tuner tag.
        info = await ft991a_read_info(host, port)
        assert info["capabilities"]["maxPowerW"] == 100
        assert info["capabilities"]["hasTuner"] is False
        assert "tuner" not in info["capabilities"]["tags"]
        capabilities = await ft991a_read_capabilities(host, port)
        assert capabilities["maxPowerW"] == 100
        assert "tuner" not in capabilities["capabilities"]

        await ft991a_post_command(host, port, "set_split", {"on": False})
        assert "FT2;" in station.wire

        # Split off again: TX is back on VFO-A on 40m.
        assert await ft991a_wait_for_state_value(host, port, "txTarget", want_a)
    finally:
        await station.aclose()


# ---------------------------------------------------------------------------
# Round 3 cuts: contour and squelch leave v1
# ---------------------------------------------------------------------------


def test_ft991a_omits_contour_and_squelch_from_v1():
    # Pre-review round 1 (P1 contour, P1 squelch): neither feature has a
    # working read path -- contour has no observation-reader, squelch has
    # no domain-driven level path -- so neither is declared. The profile
    # must not advertise, poll, or serve them.
    profile = load_rig(RIG).to_profile()
    assert "contour" not in profile.capabilities
    assert "squelch" not in profile.capabilities
    for command in (
        "get_contour",
        "set_contour",
        "get_squelch",
        "set_squelch",
    ):
        assert not profile.supports_command(command), command
    acquisition = profile.state_acquisition
    assert acquisition is not None
    squelch = FieldPath.receiver("main", "operator_controls", "squelch")
    assert not acquisition.capability_for(squelch).can_poll
    assert "squelch" not in (profile.controls or {})


# ---------------------------------------------------------------------------
# Preamp P1 fixed at zero (P2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preamp_write_keeps_p1_at_zero_without_reading_the_frequency(radio):
    # Manual PDF p.13: PA P1 is 0 fixed, P2 selects IPO/AMP1/AMP2. This
    # profile declares no [[preamp.band_groups]], so the band digit of
    # MOR-6247 is the template's fixed 0 and no FA; precedes the write: the
    # per-band preamp was shown on the FTX-1 only, and this radio keeps its
    # one PA0 form in both directions.
    await radio.set_preamp(1)
    await radio.set_preamp(2)
    writes = [c.args[0] for c in radio._transport.write.call_args_list]
    assert writes == ["PA01;", "PA02;"]
    radio._transport.query.assert_not_called()


@pytest.mark.asyncio
async def test_preamp_reads_through_fixed_p1(radio):
    radio._transport.query = AsyncMock(return_value="PA01")
    assert await radio.get_preamp() == 1
    assert radio._transport.query.call_args_list == [call("PA0;")]


# ---------------------------------------------------------------------------
# Profile-driven CT toggles (P1 CTCSS)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected_tone", "expected_tsql"),
    [
        # FT-991A CAT manual: 1 = CTCSS ENC/DEC, 2 = CTCSS ENC --
        # the reverse of the FTX-1 ordering.
        (0, False, False),
        (1, True, True),
        (2, True, False),
    ],
)
@pytest.mark.asyncio
async def test_repeater_tone_tsql_follow_the_ft991a_ct_table(
    radio, code: int, expected_tone: bool, expected_tsql: bool
):
    """The getters resolve through [tone_squelch_types], not FTX-1 codes."""
    radio._transport.query = AsyncMock(return_value=f"CT0{code}")
    assert await radio.get_repeater_tone(0) is expected_tone
    assert await radio.get_repeater_tsql(0) is expected_tsql
    radio._transport.query.assert_any_call("CT0;")


@pytest.mark.parametrize("code", [3, 4])
@pytest.mark.asyncio
async def test_repeater_tone_tsql_refuse_dcs_on_ft991a(radio, code: int):
    """CT 3/4 (DCS ENC/DEC, DCS ENC) have no two-boolean pair: MOR-2572."""
    radio._transport.query = AsyncMock(return_value=f"CT0{code}")
    for getter in (radio.get_repeater_tone, radio.get_repeater_tsql):
        with pytest.raises(ValueError, match=r"DCS/PR FREQ/REV TONE"):
            await getter(0)


@pytest.mark.parametrize(
    ("current_code", "setter", "on", "frame"),
    [
        # (tone, tsql) target: (F,F)->0, (T,F)->2, (T,T)->1 (manual PDF p.6).
        (0, "set_repeater_tone", True, "CT02;"),  # off -> ENC (no decode)
        (2, "set_repeater_tone", False, "CT00;"),  # ENC -> off
        (2, "set_repeater_tone", True, "CT02;"),  # ENC -> ENC (idempotent)
        (2, "set_repeater_tsql", True, "CT01;"),  # ENC -> ENC/DEC
        (1, "set_repeater_tsql", False, "CT02;"),  # ENC/DEC -> ENC
        (1, "set_repeater_tsql", True, "CT01;"),  # ENC/DEC idempotent
        (0, "set_repeater_tsql", False, "CT00;"),  # off idempotent
    ],
)
@pytest.mark.asyncio
async def test_ct_toggles_resolve_through_the_ft991a_table(
    radio, current_code: int, setter: str, on: bool, frame: str
):
    """Writes reverse-resolve through [tone_squelch_types] (MOR-4433 R3)."""
    radio._transport.query = AsyncMock(return_value=f"CT0{current_code}")
    radio._transport.write = AsyncMock()
    await getattr(radio, setter)(on)
    radio._transport.query.assert_awaited_once_with("CT0;")
    assert radio._transport.write.call_args_list == [call(frame)]


@pytest.mark.asyncio
async def test_tsql_on_while_tone_off_is_refused_without_a_write(radio):
    """Same two-boolean rule as FTX-1: decode cannot be on while encode is off."""
    radio._transport.query = AsyncMock(return_value="CT00")
    radio._transport.write = AsyncMock()
    with pytest.raises(ValueError, match="tone squelch cannot be on"):
        await radio.set_repeater_tsql(True)
    radio._transport.write.assert_not_awaited()


@pytest.mark.parametrize("setter", ["set_repeater_tone", "set_repeater_tsql"])
@pytest.mark.parametrize("code", [3, 4])
@pytest.mark.asyncio
async def test_ct_toggles_refuse_dcs_without_a_write(radio, setter: str, code: int):
    radio._transport.query = AsyncMock(return_value=f"CT0{code}")
    radio._transport.write = AsyncMock()
    with pytest.raises(ValueError, match="refusing to overwrite"):
        await getattr(radio, setter)(True)
    radio._transport.query.assert_awaited_once_with("CT0;")
    radio._transport.write.assert_not_awaited()


def _real_ft991a_ct_radio():
    """A real YaesuCatRadio (shipping ft991a.toml) over a scripted CT register."""
    radio = YaesuCatRadio("/dev/null", profile=load_rig(RIG))
    radio._transport._connected = True  # noqa: SLF001
    ct = {0: 0}
    writes: list[str] = []

    async def query(cmd, *args, **kwargs):
        assert cmd == "CT0;"
        return f"CT0{ct[0]}"

    async def write(cmd, *args, **kwargs):
        writes.append(cmd)
        if cmd.startswith("CT"):
            ct[0] = int(cmd[3])

    radio._transport.query = AsyncMock(side_effect=query)  # noqa: SLF001
    radio._transport.write = AsyncMock(side_effect=write)  # noqa: SLF001

    def set_ct(value: int) -> None:
        ct[0] = value

    return radio, writes, set_ct


@pytest.mark.asyncio
async def test_rigctld_tone_then_tsql_enable_encode_without_decode():
    """F TONE 1 from CT00 enables encode only; F TSQL 1 joins decode.

    Through the real rigctld entry point (RigctldHandler ->
    YaesuRouting -> YaesuCatRadio -> wire): the pre-review failure wrote
    CT01; for TONE, enabling decode as well as encode.
    """
    from rigplane.rigctld.contract import RigctldCommand, RigctldConfig
    from rigplane.rigctld.handler import RigctldHandler

    radio, writes, set_ct = _real_ft991a_ct_radio()
    handler = RigctldHandler(radio, RigctldConfig())

    def cmd(long_cmd: str, *args: str) -> RigctldCommand:
        return RigctldCommand(
            short_cmd="",
            long_cmd=long_cmd,
            args=tuple(args),
            is_set=long_cmd.startswith("set"),
        )

    set_ct(0)
    resp = await handler.execute(cmd("set_func", "TONE", "1"))
    assert resp.ok
    assert writes == ["CT02;"]

    resp = await handler.execute(cmd("get_func", "TSQL"))
    assert resp.ok
    assert resp.values == ["0"]

    resp = await handler.execute(cmd("set_func", "TSQL", "1"))
    assert resp.ok
    assert writes == ["CT02;", "CT01;"]

    resp = await handler.execute(cmd("get_func", "TSQL"))
    assert resp.ok
    assert resp.values == ["1"]
    resp = await handler.execute(cmd("get_func", "TONE"))
    assert resp.ok
    assert resp.values == ["1"]


# ---------------------------------------------------------------------------
# Sim follows the loaded contracts (P2)
# ---------------------------------------------------------------------------


def test_sim_leaves_if_unanswered_for_ft991a():
    """The profile omits get_if_status: IF; must stay unanswered (``?;``).

    The FTX-1 keeps its answered layout on the same sim build.
    """
    ft991a = YaesuCatSerialFake.from_profile(ROOT, SIM_PROFILE, rig_path=RIG)
    assert ft991a.model.handle("IF;") == "?;"
    assert ft991a.model.not_modelled.get("IF;") == 1

    ftx1 = YaesuCatSerialFake.from_profile(ROOT)
    reply = ftx1.model.handle("IF;")
    assert reply is not None and reply != "?;"
    assert reply.startswith("IF") and reply.endswith(";")


def test_sim_refuses_squelch_for_ft991a_but_serves_ftx1():
    """v1 declares no squelch command: SQ reads and writes answer ``?;``."""
    ft991a = YaesuCatSerialFake.from_profile(ROOT, SIM_PROFILE, rig_path=RIG)
    assert ft991a.model.handle("SQ0;") == "?;"
    assert ft991a.model.handle("SQ0050;") == "?;"

    ftx1 = YaesuCatSerialFake.from_profile(ROOT)
    assert ftx1.model.handle("SQ0050;") is None
    assert ftx1.model.handle("SQ0;") == "SQ0050;"


# ---------------------------------------------------------------------------
# CW break-in delay (MOR-6305, MOR-6306): SD, manual PDF p.17
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_break_in_delay_is_published_and_written_in_milliseconds(radio):
    """P1 is the delay itself, 0030-3000 msec, on menu 057's 10 ms step."""
    domain = radio.profile.controls["break_in_delay"]
    assert (domain["raw_min"], domain["raw_max"], domain["raw_step"]) == (30, 3000, 10)
    assert domain["display_unit"] == "ms"

    for frame, delay_ms in (("SD0030", 30), ("SD0260", 260), ("SD3000", 3000)):
        radio._transport.query.return_value = frame
        assert await radio.get_break_in_delay() == delay_ms
        await radio.set_break_in_delay(delay_ms)
        radio._transport.write.assert_awaited_with(f"{frame};")

    radio._transport.write.reset_mock()
    for off_domain in (20, 255, 3010):
        with pytest.raises(ValueError, match="break_in_delay"):
            await radio.set_break_in_delay(off_domain)
    radio._transport.write.assert_not_awaited()


@pytest.mark.realtime(
    reason="real HTTP socket and the production backend poller/readback path"
)
@pytest.mark.asyncio
async def test_break_in_delay_end_to_end_over_http_with_cat_sim(monkeypatch):
    """MOR-6306: web command, CAT write and the read-back state are one path."""
    station = await serve_ft991a_over_http(monkeypatch)
    try:
        await ft991a_wait_for_state_value(
            station.host, station.port, "breakInDelay", 200
        )
        # Above 255 ms: the value the old 0..255 slider could not show.
        await _http_post_command(
            station.host, station.port, "set_break_in_delay", {"level": 1500}
        )
        await ft991a_wait_for_state_value(
            station.host, station.port, "breakInDelay", 1500
        )
        assert "SD1500;" in station.wire
    finally:
        await station.aclose()

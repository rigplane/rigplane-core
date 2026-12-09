"""C2 RED: adapter Tier A/B writes (MOR-3821, spec 5.5/5.6/5.7)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.profiles.rig_loader import discover_rigs, load_rig
from rigplane.runtime.radio import IcomRadio
from rigplane.tci.handler import CommandOutcome
from rigplane.tci_adapter.notifier import announced_modulations
from rigplane.testing.timing import await_until

from tci_adapter_stub import (
    StubAuthority,
    StubCommandQueue,
    StubCommandService,
    StubIcomRadio,
    StubMinimalRadio,
    StubProfile,
    StubWattsRadio,
    build_store,
    make_handler,
    observe,
)
from test_rigctld_ftx_split_gate import FtxSplitPeer


RIGS = Path(__file__).resolve().parents[1] / "rigs"


@pytest.mark.parametrize("rig", discover_rigs(RIGS).values(), ids=lambda rig: rig.model)
async def test_shipped_profile_modulations(rig):
    profile = rig.to_profile()
    if profile.model in {"FTX-1", "FT-991A"}:
        radio = YaesuCatRadio("/dev/null", profile=rig, audio_driver=Mock())
    elif rig.protocol_type == "civ":
        radio = IcomRadio("offline", profile=profile)
    else:
        # TX-500 has profile metadata and no native Core backend.
        assert announced_modulations(SimpleNamespace(profile=profile)) == ()
        return
    expected = ("AM", "LSB", "USB", "CW", "FM")
    if profile.model in {"FTX-1", "IC-705"}:
        expected += ("WFM",)
    if profile.model.startswith("IC-") or profile.model in {"FTX-1", "FT-991A"}:
        expected += ("DIGL", "DIGU")
    assert announced_modulations(radio) == expected
    if rig.protocol_type == "civ":
        store = _loaded_store()
        fake = StubIcomRadio(profile=profile, observe_store=store)
        fake.supports_command = radio.supports_command
        handler = make_handler(radio=fake, store=store)
        for name in expected:
            reply = (f"modulation:0,{name};",)
            assert (
                await handler.on_command("modulation", ("0", name))
            ).to_others == reply
            assert (await handler.on_command("modulation", ("0",))).to_sender == reply
        assert not fake.b_mode_writes


def _loaded_store(*, data_mode: int | None = 0):  # type: ignore[no-untyped-def]
    fields = {
        FieldPath.active("main", "freq_mode", "freq_hz"): 14_074_000,
        FieldPath.active("main", "freq_mode", "mode"): "USB",
        FieldPath.global_("tx_state", "split"): False,
        FieldPath.global_("operator_controls", "rit_freq"): 0,
        FieldPath.global_("tx_state", "rit_on"): False,
        FieldPath.global_("tx_state", "rit_tx"): False,
        FieldPath.global_("operator_controls", "power_level"): 0.5,
    }
    if data_mode is not None:
        fields[FieldPath.active("main", "freq_mode", "data_mode")] = data_mode
    return build_store(fields)


@pytest.mark.parametrize(
    ("rig", "initial", "initial_modulation", "native"),
    [
        ("ftx1", "USB", "USB", "CW-U"),
        ("ftx1", "CW-L", "CW", "CW-L"),
        ("ic705", "CW-R", "CW", "CW"),
        ("ic7610", "USB", "USB", "CW"),
    ],
)
async def test_profile_cw_modulation_prefers_native_name_or_keeps_family_sideband(
    rig, initial, initial_modulation, native
):
    profile = load_rig(RIGS / f"{rig}.toml").to_profile()
    store = _loaded_store()
    observe(store, FieldPath.active("main", "freq_mode", "mode"), initial)
    radio = StubIcomRadio(profile=profile, mode_a=initial, observe_store=store)
    handler = make_handler(radio=radio, store=store)
    assert "CW" in next(
        line
        for line in await handler.on_connect()
        if line.startswith("modulations_list:")
    )
    assert (await handler.on_command("modulation", ("0",))).to_sender == (
        f"modulation:0,{initial_modulation};",
    )
    assert (await handler.on_command("modulation", ("0", "CW"))).to_others == (
        "modulation:0,CW;",
    )
    assert radio.mode_a == native
    assert (await handler.on_command("modulation", ("0",))).to_sender == (
        "modulation:0,CW;",
    )
    assert not radio.b_mode_writes


def _yaesu_radio_and_peer(profile):
    radio = YaesuCatRadio("/dev/null", profile=profile, audio_driver=Mock())
    radio._transport._connected = True
    peer = FtxSplitPeer()

    radio._transport.query = AsyncMock(side_effect=peer.query)
    radio._transport.write = AsyncMock(side_effect=peer.write)
    return radio, peer


@pytest.mark.parametrize("rig", ["ftx1", "ft991a"])
async def test_yaesu_modulation_native_wire(rig):
    radio, peer = _yaesu_radio_and_peer(load_rig(RIGS / f"{rig}.toml"))
    store = _loaded_store(data_mode=None)
    handler = make_handler(radio=radio, store=store)
    codes = {
        "AM": "5",
        "LSB": "1",
        "USB": "2",
        "CW": "3",
        "FM": "4",
        "WFM": "0",
        "DIGL": "8",
        "DIGU": "C",
    }
    for name in announced_modulations(radio):
        assert (await handler.on_command("modulation", ("0", name))).to_others == (
            f"modulation:0,{name};",
        )
        assert peer.modes[0] == codes[name]
        assert peer.modes[1] == "1"
    assert all(frame.startswith("MD0") for frame in peer.writes)


@pytest.mark.parametrize(
    ("metadata", "initial_code", "expected_code"),
    [
        pytest.param("entries", "2", "3", id="entries"),
        pytest.param("family", "2", "3", id="family"),
        pytest.param("entries", "7", "7", id="entries-cw-l"),
        pytest.param("family", "7", "7", id="family-cw-l"),
    ],
)
async def test_profile_cw_modulation_round_trips_with_one_metadata_source(
    metadata, initial_code, expected_code
):
    rig = load_rig(RIGS / "ftx1.toml")
    rig = replace(
        rig,
        modes=("USB", "CW-U", "CW-L"),
        mode_codes=("2", "3", "7"),
        mode_families={"cw": ("CW-U", "CW-L")} if metadata == "family" else {},
        mode_entries=(
            {name: rig.mode_entries[name] for name in ("CW-U", "CW-L")}
            if metadata == "entries"
            else {}
        ),
    )
    radio, peer = _yaesu_radio_and_peer(rig)
    peer.modes[0] = initial_code
    store = _loaded_store(data_mode=None)
    handler = make_handler(radio=radio, store=store)

    assert "CW" in announced_modulations(radio)
    assert (await handler.on_command("modulation", ("0", "CW"))).to_others == (
        "modulation:0,CW;",
    )
    assert peer.modes == {0: expected_code, 1: "1"}
    assert peer.writes == [f"MD0{expected_code};"]

    # Use a fresh session so a previous write's cached answer can't mask a failure.
    for code in ("3", "7"):
        handler = make_handler(radio=radio, store=store)
        peer.modes[0] = code
        assert (await handler.on_command("modulation", ("0",))).to_sender == (
            "modulation:0,CW;",
        )


@pytest.mark.parametrize(("native", "modulation"), [("FM-N", "FM"), ("AM-N", "AM")])
async def test_yaesu_narrow_mode_projects_front_panel_change(native, modulation):
    rig = load_rig(RIGS / "ftx1.toml")
    radio, peer = _yaesu_radio_and_peer(rig)
    store = _loaded_store(data_mode=None)
    handler = make_handler(radio=radio, store=store)
    peer.modes[0] = rig.mode_codes[rig.modes.index(native)]

    assert (await handler.on_command("modulation", ("0",))).to_sender == (
        f"modulation:0,{modulation};",
    )


@pytest.mark.parametrize("mode", ["AM", "FM"])
@pytest.mark.parametrize(
    "rig", ["ic705", "ic7300", "ic7300mk2", "ic7610", "ic905", "ic9700"]
)
async def test_plain_modulation_clears_retained_data(rig, mode):
    profile = load_rig(RIGS / f"{rig}.toml").to_profile()
    radio = StubIcomRadio(profile=profile, data_a=1)
    handler = make_handler(radio=radio, store=_loaded_store())
    assert (await handler.on_command("modulation", ("0", mode))).to_others == (
        f"modulation:0,{mode};",
    )
    assert radio.data_a == 0


async def test_failed_modulation_logs_reason_and_only_replies_to_requester(caplog):
    radio, peer = _yaesu_radio_and_peer(load_rig(RIGS / "ftx1.toml"))
    peer.modes[0] = "1"
    peer.reject = "MD03;"
    handler = make_handler(radio=radio, store=_loaded_store())
    result = await handler.on_command("modulation", ("0", "CW"))
    assert result.to_sender == ("modulation:0,LSB;",)
    assert result.to_others == ()
    assert "modulation 'CW' refused: ?;" in caplog.text
    assert peer.writes == ["MD03;"]
    assert (await handler.on_command("modulation", ("0",))).to_sender == (
        "modulation:0,LSB;",
    )


@pytest.fixture()
def tcp_available() -> None:
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
    except OSError as exc:
        pytest.skip(f"loopback bind unavailable: {exc}")
    finally:
        probe.close()


def _pump(radio, store):  # type: ignore[no-untyped-def]
    """Simulate the command pump: apply queued split writes to radio+store."""

    def _execute(intent):  # type: ignore[no-untyped-def]
        if intent.name == "set_split_freq":
            hz = int(intent.params["freq_hz"])
            radio.freq_b = hz
            observe(
                store,
                FieldPath.active("sub", "freq_mode", "freq_hz"),
                hz,
            )

    return _execute


async def test_vfo_a_set_round_trip() -> None:
    radio = StubIcomRadio()
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("vfo", ("0", "0", "14075000"))
    assert outcome.to_sender == ("vfo:0,0,14075000;",)
    assert outcome.to_others == ("vfo:0,0,14075000;",)
    assert radio.freq_a == 14_075_000


async def test_vfo_b_set_survives_split_toggle() -> None:
    radio = StubIcomRadio(mode_b="LSB", data_b=1)
    store = _loaded_store()
    handler = make_handler(radio=radio, store=store)
    assert (await handler.on_command("vfo", ("0", "1", "14076000"))).to_sender == (
        "vfo:0,1,14076000;",
    )
    assert radio.freq_b == 14_076_000
    assert (await handler.on_command("split_enable", ("0", "false"))).to_sender == (
        "split_enable:0,false;",
    )
    assert (await handler.on_command("vfo", ("0", "1"))).to_sender == (
        "vfo:0,1,14076000;",
    )
    assert (await handler.on_command("split_enable", ("0", "true"))).to_sender == (
        "split_enable:0,true;",
    )
    assert (await handler.on_command("vfo", ("0", "1"))).to_sender == (
        "vfo:0,1,14076000;",
    )
    assert (radio.mode_b, radio.data_b) == ("LSB", 1)


async def test_vfo_b_without_surface_echoes_current() -> None:
    handler = make_handler(radio=StubMinimalRadio(), store=_loaded_store())
    outcome = await handler.on_command("vfo", ("0", "1", "14076000"))
    assert outcome.to_sender == ("vfo:0,1,14074000;",)
    assert outcome.to_others == ()


async def test_modulation_set_usb_clears_data() -> None:
    radio = StubIcomRadio(data_a=1)
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("modulation", ("0", "USB"))
    assert outcome.to_sender == ("modulation:0,USB;",)
    assert radio.mode_a == "USB"
    assert radio.data_a == 0


async def test_modulation_set_digu_applies_policy_numeric() -> None:
    profile = StubProfile(modes=("AM", "LSB", "USB", "CW", "FM"), data_mode_count=3)
    radio = StubIcomRadio(profile=profile)
    radio.mod_inputs = {2: 0}
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("modulation", ("0", "DIGU"))
    assert outcome.to_sender == ("modulation:0,DIGU;",)
    assert outcome.to_others == ("modulation:0,DIGU;",)
    assert radio.mode_a == "USB"
    assert radio.data_a == 2
    assert radio.mod_inputs.get(2) == 5


@pytest.mark.parametrize("input_accepted", [True, False])
async def test_modulation_set_digu_programs_and_checks_lan_data1(
    input_accepted, monkeypatch, caplog
) -> None:
    profile = load_rig(RIGS / "ic7300mk2.toml").to_profile()
    store = _loaded_store()
    radio = StubIcomRadio(
        model=profile.model, profile=profile, observe_store=store, mod_inputs={1: 0}
    )
    runtime = IcomRadio("offline", profile=profile)
    radio.supports_command = runtime.supports_command
    handler = make_handler(radio=radio, store=store)
    if not input_accepted:
        monkeypatch.setattr(radio, "set_data1_mod_input", AsyncMock())

    result = await handler.on_command("modulation", ("0", "DIGU"))
    assert result.to_sender == ("modulation:0,DIGU;",)
    assert radio.data_a == 1
    assert radio.data_b == 0
    assert not radio.b_mode_writes
    if input_accepted:
        assert result.to_others == ("modulation:0,DIGU;",)
        assert radio.mod_inputs[1] == 5
    else:
        assert result.to_others == ()
        assert "DATA1 MOD input readback is 0, expected 5" in caplog.text


async def test_modulation_digu_without_data_surface_degrades() -> None:
    handler = make_handler(radio=StubMinimalRadio(), store=_loaded_store())
    outcome = await handler.on_command("modulation", ("0", "DIGU"))
    assert outcome.to_sender == ("modulation:0,USB;",)
    assert outcome.to_others == ()


async def test_modulation_set_digu_bool_fallback_on_serial_route() -> None:
    radio = StubIcomRadio()
    radio.backend_id = "icom_serial"
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("modulation", ("0", "DIGU"))
    assert outcome.to_sender == ("modulation:0,DIGU;",)
    assert radio.mode_a == "USB"
    assert radio.data_a == 1


async def test_modulation_outside_list_degrades_to_read() -> None:
    handler = make_handler(radio=StubIcomRadio(), store=_loaded_store())
    assert (await handler.on_command("modulation", ("0", "NFM"))).to_sender == (
        "modulation:0,USB;",
    )
    assert (await handler.on_command("modulation", ("0", "BOGUS"))).to_sender == (
        "modulation:0,USB;",
    )


async def test_modulation_targets_only_main_while_split_on() -> None:
    radio = StubIcomRadio(split=True, mode_b="LSB", data_b=2)
    store = _loaded_store()
    observe(store, FieldPath.global_("tx_state", "split"), True)
    handler = make_handler(radio=radio, store=store)

    assert (await handler.on_command("modulation", ("0", "CW"))).to_others == (
        "modulation:0,CW;",
    )
    assert radio.mode_a == "CW"
    assert (radio.mode_b, radio.data_b) == ("LSB", 2)
    assert not radio.b_mode_writes


async def test_split_without_capability_echoes_false() -> None:
    handler = make_handler(radio=StubMinimalRadio(), store=_loaded_store())
    outcome = await handler.on_command("split_enable", ("0", "true"))
    assert outcome.to_sender == ("split_enable:0,false;",)
    assert outcome.to_others == ()


async def test_rit_xit_round_trip() -> None:
    radio = StubIcomRadio()
    handler = make_handler(radio=radio, store=_loaded_store())
    # Offset writes change only the offset (gate handler:803): the enable
    # state is untouched until the separate enable command runs.
    assert (await handler.on_command("rit_offset", ("0", "100"))).to_sender == (
        "rit_offset:0,100;",
    )
    assert radio.rit_freq == 100
    assert radio.rit_on is False
    assert (await handler.on_command("xit_offset", ("0", "-50"))).to_sender == (
        "xit_offset:0,-50;",
    )
    assert radio.rit_freq == -50
    assert radio.rit_tx is False
    assert (await handler.on_command("rit_enable", ("0", "true"))).to_sender == (
        "rit_enable:0,true;",
    )
    assert radio.rit_on is True
    assert (await handler.on_command("rit_enable", ("0", "false"))).to_sender == (
        "rit_enable:0,false;",
    )
    assert radio.rit_on is False


async def test_rit_without_capability_echoes_current() -> None:
    handler = make_handler(radio=StubMinimalRadio(), store=_loaded_store())
    outcome = await handler.on_command("rit_offset", ("0", "100"))
    assert outcome.to_sender == ("rit_offset:0,0;",)
    assert outcome.to_others == ()


async def test_drive_set_raw255_scales() -> None:
    radio = StubIcomRadio()
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("drive", ("0", "50"))
    assert outcome.to_sender == ("drive:0,50;",)
    assert outcome.to_others == ("drive:0,50;",)
    assert radio.rf_power == 128


async def test_drive_set_watts_native_scales() -> None:
    radio = StubWattsRadio()
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("drive", ("0", "50"))
    assert outcome.to_sender == ("drive:0,50;",)
    assert radio.rf_power == 50


async def test_drive_out_of_domain_degrades_to_read() -> None:
    handler = make_handler(radio=StubIcomRadio(), store=_loaded_store())
    assert (await handler.on_command("drive", ("0", "150"))).to_sender == (
        "drive:0,50;",
    )
    assert (await handler.on_command("drive", ("0", "abc"))).to_sender == (
        "drive:0,50;",
    )


async def test_failed_write_answers_actual_state_to_requester_only() -> None:
    radio = StubIcomRadio()
    radio.fail_on.add("set_freq")
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("vfo", ("0", "0", "14075000"))
    assert outcome.to_sender == ("vfo:0,0,14074000;",)
    assert outcome.to_others == ()


async def test_cw_keyer_speed_set() -> None:
    radio = StubIcomRadio()
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("cw_keyer_speed", ("25",))
    assert outcome.to_sender == ("cw_keyer_speed:25;",)
    assert radio.key_speed == 25


async def test_tx_enable_set_answers_current() -> None:
    handler = make_handler(radio=StubIcomRadio(), store=_loaded_store())
    outcome = await handler.on_command("tx_enable", ("0", "true"))
    assert outcome.to_sender == ("tx_enable:0,false;",)
    assert outcome.to_others == ()


async def test_start_stop_echo_and_spots_dropped() -> None:
    handler = make_handler(radio=StubIcomRadio(), store=_loaded_store())
    start_outcome = await handler.on_command("start", ())
    assert start_outcome.to_sender == ("start;",)
    assert start_outcome.to_others == ("start;",)
    stop_outcome = await handler.on_command("stop", ())
    assert stop_outcome.to_sender == ("stop;",)
    assert stop_outcome.to_others == ("stop;",)
    assert await handler.on_command("spot", ("W1AW", "CW", "14074000", "1", "x")) == (
        CommandOutcome()
    )
    assert await handler.on_command("spot_delete", ("W1AW",)) == CommandOutcome()
    assert await handler.on_command("spot_clear", ()) == CommandOutcome()


async def test_managed_split_freq_write_goes_through_queue() -> None:
    radio = StubIcomRadio()
    store = _loaded_store()
    queue = StubCommandQueue(execute=_pump(radio, store))
    handler = make_handler(
        radio=radio,
        store=store,
        authority=StubAuthority(),
        queue=queue,
        service=StubCommandService(),
    )
    outcome = await handler.on_command("vfo", ("0", "1", "14076000"))
    assert outcome.to_sender == ("vfo:0,1,14076000;",)
    assert queue.entries and queue.entries[0].name == "set_split_freq"
    assert radio.freq_b == 14_076_000


@pytest.mark.timeout(60)
async def test_conformance_product_surface_through_socket(
    tcp_available: None,
) -> None:
    """Gate tests finding: channel-B, split, RIT/XIT, keyer over a real socket.

    A real leaf server plus the real ``eesdr-tci`` client: every remaining
    user-visible write travels the entry-point-to-outcome path (managed
    channel-B writes through the production queue), asserting the final
    radio/state outcomes with hardware faked.
    """
    import asyncio

    import pytest

    pytest.importorskip("eesdr_tci")
    import importlib

    from rigplane.tci_adapter.server import TciAdapterServer

    listener_mod = importlib.import_module("eesdr_tci.listener")

    store = _loaded_store()
    radio = StubIcomRadio()
    radio.observe_store = store
    queue: StubCommandQueue = StubCommandQueue(execute=_pump(radio, store))
    handler = make_handler(
        radio=radio,
        store=store,
        authority=StubAuthority(),
        queue=queue,
        service=StubCommandService(),
    )
    server = TciAdapterServer(
        radio=radio,
        state_store=store,
        handler_factory=lambda owner: handler,
        host="127.0.0.1",
        port=0,
    )
    await server.start()
    listener = listener_mod.Listener(f"ws://127.0.0.1:{server.bound_port}")
    seen: list = []

    async def _record(name, rx, sub_rx, params):  # type: ignore[no-untyped-def]
        seen.append((name, rx, sub_rx, params))

    for name in (
        "VFO",
        "SPLIT_ENABLE",
        "RIT_OFFSET",
        "XIT_OFFSET",
        "RIT_ENABLE",
        "XIT_ENABLE",
        "CW_KEYER_SPEED",
        "CW_MACROS_SPEED",
    ):
        listener.add_param_listener(name, _record)
    try:
        await listener.start()
        await listener.ready()
        seen.clear()

        async def _send_and_wait(cmd: str, want: tuple) -> None:  # type: ignore[no-untyped-def]
            await listener.send(cmd)
            # A real socket delivery: wait for the echo event itself,
            # bounded in real time (MOR-4075).
            await await_until(
                lambda: want in seen,
                timeout=5.0,
                description=f"{cmd} echo to arrive",
            )

        # Channel B through the managed queue (production queue path).
        await _send_and_wait("vfo:0,1,14076000;", ("VFO", 0, 1, 14076000))
        assert radio.freq_b == 14_076_000
        assert queue.entries and queue.entries[0].name == "set_split_freq"
        # Split toggles never erase the programmed channel 1.
        await _send_and_wait("split_enable:0,true;", ("SPLIT_ENABLE", 0, None, True))
        assert radio.split is True
        await listener.send("vfo:0,1;")
        await _send_and_wait("split_enable:0,false;", ("SPLIT_ENABLE", 0, None, False))
        assert radio.split is False
        # RIT/XIT offsets leave the enable state untouched over the wire.
        await _send_and_wait("rit_offset:0,100;", ("RIT_OFFSET", 0, None, 100))
        assert radio.rit_freq == 100
        assert radio.rit_on is False
        await _send_and_wait("xit_offset:0,-50;", ("XIT_OFFSET", 0, None, -50))
        assert radio.rit_freq == -50
        assert radio.rit_tx is False
        await _send_and_wait("rit_enable:0,true;", ("RIT_ENABLE", 0, None, True))
        assert radio.rit_on is True
        await _send_and_wait("xit_enable:0,true;", ("XIT_ENABLE", 0, None, True))
        assert radio.rit_tx is True
        # Keyer speeds reach the radio.
        await _send_and_wait("cw_keyer_speed:25;", ("CW_KEYER_SPEED", None, None, 25))
        assert radio.key_speed == 25
        await _send_and_wait("cw_macros_speed:30;", ("CW_MACROS_SPEED", None, None, 30))
        assert radio.key_speed == 30
    finally:
        listener.shutdown()
        # wait() returns once the connection task ends; join it as a task
        # and bound the join in real time instead of raising a timeout.
        # The join may lose a race with the server's own close reply, so a
        # missed bound is not a test failure (MOR-4075).
        wait_task = asyncio.create_task(listener.wait())
        try:
            await await_until(
                wait_task.done,
                timeout=5.0,
                description="listener connection task to end",
            )
        except AssertionError:
            pass
        current = asyncio.current_task()
        for task in [
            t for t in asyncio.all_tasks() if t is not current and not t.done()
        ]:
            task.cancel()
        await asyncio.gather(
            *[t for t in asyncio.all_tasks() if t is not current],
            return_exceptions=True,
        )
        await server.stop()


@pytest.mark.timeout(60)
async def test_conformance_write_round_trip(tcp_available: None) -> None:
    import asyncio

    import pytest

    pytest.importorskip("eesdr_tci")
    import importlib

    from rigplane.tci_adapter.server import TciAdapterServer

    listener_mod = importlib.import_module("eesdr_tci.listener")

    store = _loaded_store()
    radio = StubIcomRadio()
    radio.observe_store = store
    handler = make_handler(radio=radio, store=store)
    server = TciAdapterServer(
        radio=radio,
        state_store=store,
        handler_factory=lambda owner: handler,
        host="127.0.0.1",
        port=0,
    )
    await server.start()
    listener = listener_mod.Listener(f"ws://127.0.0.1:{server.bound_port}")
    seen: list = []

    async def _record(name, rx, sub_rx, params):  # type: ignore[no-untyped-def]
        seen.append((name, rx, sub_rx, params))

    listener.add_param_listener("VFO", _record)
    listener.add_param_listener("DRIVE", _record)
    try:
        await listener.start()
        await listener.ready()
        seen.clear()
        await listener.send("vfo:0,0,14075000;")
        # Real socket deliveries: wait for each echo event itself,
        # bounded in real time (MOR-4075).
        await await_until(
            lambda: [s for s in seen if s[0] == "VFO"],
            timeout=5.0,
            description="VFO echo to arrive",
        )
        assert seen[-1] == ("VFO", 0, 0, 14075000)
        await listener.send("drive:0,75;")
        await await_until(
            lambda: [s for s in seen if s[0] == "DRIVE"],
            timeout=5.0,
            description="DRIVE echo to arrive",
        )
        assert seen[-1] == ("DRIVE", 0, None, 75)
    finally:
        listener.shutdown()
        # wait() returns once the connection task ends; join it as a task
        # and bound the join in real time instead of raising a timeout.
        # The join may lose a race with the server's own close reply, so a
        # missed bound is not a test failure (MOR-4075).
        wait_task = asyncio.create_task(listener.wait())
        try:
            await await_until(
                wait_task.done,
                timeout=5.0,
                description="listener connection task to end",
            )
        except AssertionError:
            pass
        current = asyncio.current_task()
        for task in [
            t for t in asyncio.all_tasks() if t is not current and not t.done()
        ]:
            task.cancel()
        await asyncio.gather(
            *[t for t in asyncio.all_tasks() if t is not current],
            return_exceptions=True,
        )
        await server.stop()

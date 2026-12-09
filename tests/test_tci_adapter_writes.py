"""C2 RED: adapter Tier A/B writes (MOR-3821, spec 5.5/5.6/5.7)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.profiles.rig_loader import load_rig
from rigplane.tci.handler import CommandOutcome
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


_RIGS = Path(__file__).resolve().parents[1] / "rigs"
_MODE_A = FieldPath.active("main", "freq_mode", "mode")


def _yaesu_radio_and_peer(rig):
    radio = YaesuCatRadio("/dev/null", profile=rig, audio_driver=Mock())
    radio._transport._connected = True
    peer = FtxSplitPeer()
    radio._transport.query = AsyncMock(side_effect=peer.query)
    radio._transport.write = AsyncMock(side_effect=peer.write)
    return radio, peer


@pytest.mark.parametrize(
    ("metadata", "initial_code", "expected_code", "default_code"),
    [
        ("entries", "2", "3", "3"),
        ("entries", "7", "7", "3"),
        ("family", "2", "7", "7"),
        ("family", "3", "3", "7"),
    ],
)
async def test_profile_cw_modulation_round_trips_with_one_metadata_source(
    metadata, initial_code, expected_code, default_code
):
    rig = load_rig(_RIGS / "ftx1.toml")
    rig = replace(
        rig,
        mode_families={"cw": ("CW-L", "CW-U")} if metadata == "family" else {},
        mode_entries=rig.mode_entries if metadata == "entries" else {},
    )
    radio, peer = _yaesu_radio_and_peer(rig)
    peer.modes[0] = initial_code
    store = _loaded_store()
    handler = make_handler(radio=radio, store=store)
    [line] = [
        line for line in await handler.on_connect() if line.startswith("modulations_list:")
    ]
    announced = line.removeprefix("modulations_list:").removesuffix(";").split(",")
    assert "CW" in announced
    assert (await handler.on_command("modulation", ("0", "CW"))).to_others == (
        "modulation:0,CW;",
    )
    assert peer.writes == [f"MD0{expected_code};", f"MD1{default_code};"]

    for native in ("CW-U", "CW-L"):
        observe(store, _MODE_A, native)
        # A fresh session proves that readback comes from the published mode.
        handler = make_handler(radio=radio, store=store)
        assert "modulation:0,CW;" in await handler.on_connect()
        assert (await handler.on_command("modulation", ("0",))).to_sender == (
            "modulation:0,CW;",
        )


async def test_icom_profile_cw_uses_native_mode():
    profile = load_rig(_RIGS / "ic705.toml").to_profile()
    store = _loaded_store()
    observe(store, _MODE_A, "CW_R")
    radio = StubIcomRadio(profile=profile, mode_a="CW_R", observe_store=store)
    handler = make_handler(radio=radio, store=store)
    assert (await handler.on_command("modulation", ("0",))).to_sender == (
        "modulation:0,CW;",
    )
    assert (await handler.on_command("modulation", ("0", "CW"))).to_others == (
        "modulation:0,CW;",
    )
    assert radio.mode_a == "CW"


@pytest.mark.parametrize(("native", "modulation"), [("FM-N", "FM"), ("AM-N", "AM")])
async def test_yaesu_narrow_mode_projects_front_panel_change(native, modulation):
    radio, _ = _yaesu_radio_and_peer(load_rig(_RIGS / "ftx1.toml"))
    store = _loaded_store()
    handler = make_handler(radio=radio, store=store)
    observe(store, _MODE_A, native)
    assert (await handler.on_command("modulation", ("0",))).to_sender == (
        f"modulation:0,{modulation};",
    )


async def test_failed_modulation_logs_reason_and_only_replies_to_requester(caplog):
    radio, peer = _yaesu_radio_and_peer(load_rig(_RIGS / "ftx1.toml"))
    peer.modes[0] = "1"
    peer.reject = "MD03;"
    store = _loaded_store()
    observe(store, _MODE_A, "LSB")
    handler = make_handler(radio=radio, store=store)
    result = await handler.on_command("modulation", ("0", "CW"))
    assert result.to_sender == ("modulation:0,LSB;",)
    assert result.to_others == ()
    assert "modulation 'CW' refused: ?;" in caplog.text
    assert peer.writes == ["MD03;"]


def _loaded_store():  # type: ignore[no-untyped-def]
    return build_store(
        {
            FieldPath.active("main", "freq_mode", "freq_hz"): 14_074_000,
            FieldPath.active("main", "freq_mode", "mode"): "USB",
            FieldPath.active("main", "freq_mode", "data_mode"): 0,
            FieldPath.global_("tx_state", "split"): False,
            FieldPath.global_("operator_controls", "rit_freq"): 0,
            FieldPath.global_("tx_state", "rit_on"): False,
            FieldPath.global_("tx_state", "rit_tx"): False,
            FieldPath.global_("operator_controls", "power_level"): 0.5,
        }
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


async def _send_and_wait(listener, seen, cmd: str, want: tuple) -> tuple:  # type: ignore[no-untyped-def]
    """Send ``cmd`` over the socket and return its echo once the server processed it.

    The wanted line turning up proves nothing on its own (MOR-5244). The
    server's notifier poll re-sends the whole state after the first store
    change (its own notifier is never seeded by the init burst), so ``want``
    is already in ``seen``, or arrives while ``cmd`` is still being written:
    a ``split_enable:0,false;`` projected before the server applied our own
    ``split_enable:0,false;`` passed for its echo. A read-only ``device;``
    sent after ``cmd`` fences it: the server answers a session's commands
    in order, so that reply exists only once ``cmd`` was processed. The
    echo is then the last line of its parameter before that reply (a
    client shows the last value it received; a line the poll projected
    earlier is flushed before a reply sent later).
    """
    mark = len(seen)
    await listener.send(cmd)
    await listener.send("device;")
    await await_until(
        lambda: any(event[0] == "DEVICE" for event in seen[mark:]),
        timeout=5.0,
        description=f"reply to the device read sent after {cmd!r}",
    )
    fence = next(i for i in range(mark, len(seen)) if seen[i][0] == "DEVICE")
    answered = [event for event in seen[mark:fence] if event[:3] == want[:3]]
    assert answered and answered[-1] == want, (cmd, want, seen[mark:fence])
    return answered[-1]


async def test_vfo_a_set_round_trip() -> None:
    radio = StubIcomRadio()
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("vfo", ("0", "0", "14075000"))
    assert outcome.to_sender == ("vfo:0,0,14075000;",)
    assert outcome.to_others == ("vfo:0,0,14075000;",)
    assert radio.freq_a == 14_075_000


async def test_vfo_b_set_survives_split_toggle() -> None:
    radio = StubIcomRadio()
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


async def test_modulation_set_syncs_b_while_split_on() -> None:
    radio = StubIcomRadio()
    store = build_store(
        {
            FieldPath.active("main", "freq_mode", "freq_hz"): 14_074_000,
            FieldPath.active("main", "freq_mode", "mode"): "USB",
            FieldPath.active("main", "freq_mode", "data_mode"): 0,
            FieldPath.global_("tx_state", "split"): True,
        }
    )
    handler = make_handler(radio=radio, store=store)
    await handler.on_command("modulation", ("0", "CW"))
    assert radio.b_mode_writes, "B must track A while split is on"
    last = radio.b_mode_writes[-1]
    assert last["mode"] == 0x03
    assert last["selected"] is False


async def test_split_enable_on_syncs_b_mode() -> None:
    radio = StubIcomRadio()
    handler = make_handler(radio=radio, store=_loaded_store())
    await handler.on_command("split_enable", ("0", "true"))
    assert radio.b_mode_writes, "enabling split syncs B to A"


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
        "DEVICE",
    ):
        listener.add_param_listener(name, _record)
    try:
        await listener.start()
        await listener.ready()
        seen.clear()

        async def _send(cmd: str, want: tuple) -> None:
            await _send_and_wait(listener, seen, cmd, want)

        # Channel B through the managed queue (production queue path).
        await _send("vfo:0,1,14076000;", ("VFO", 0, 1, 14076000))
        assert radio.freq_b == 14_076_000
        assert queue.entries and queue.entries[0].name == "set_split_freq"
        # Split toggles never erase the programmed channel 1.
        await _send("split_enable:0,true;", ("SPLIT_ENABLE", 0, None, True))
        assert radio.split is True
        await listener.send("vfo:0,1;")
        await _send("split_enable:0,false;", ("SPLIT_ENABLE", 0, None, False))
        assert radio.split is False
        # RIT/XIT offsets leave the enable state untouched over the wire.
        await _send("rit_offset:0,100;", ("RIT_OFFSET", 0, None, 100))
        assert radio.rit_freq == 100
        assert radio.rit_on is False
        await _send("xit_offset:0,-50;", ("XIT_OFFSET", 0, None, -50))
        assert radio.rit_freq == -50
        assert radio.rit_tx is False
        await _send("rit_enable:0,true;", ("RIT_ENABLE", 0, None, True))
        assert radio.rit_on is True
        await _send("xit_enable:0,true;", ("XIT_ENABLE", 0, None, True))
        assert radio.rit_tx is True
        # Keyer speeds reach the radio.
        await _send("cw_keyer_speed:25;", ("CW_KEYER_SPEED", None, None, 25))
        assert radio.key_speed == 25
        await _send("cw_macros_speed:30;", ("CW_MACROS_SPEED", None, None, 30))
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
    listener.add_param_listener("DEVICE", _record)
    try:
        await listener.start()
        await listener.ready()
        seen.clear()
        vfo = ("VFO", 0, 0, 14075000)
        assert await _send_and_wait(listener, seen, "vfo:0,0,14075000;", vfo) == vfo
        drive = ("DRIVE", 0, None, 75)
        assert await _send_and_wait(listener, seen, "drive:0,75;", drive) == drive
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

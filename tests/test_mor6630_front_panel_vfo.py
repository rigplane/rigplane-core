"""A front-panel VFO selection must not leave a false A/B binding in web state."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.ic705.serial import Ic705SerialRadio, XieguSerialRadio
from rigplane.backends.ic7300.serial import Ic7300SerialRadio
from rigplane.commands import build_civ_frame, parse_civ_frame
from rigplane.core.radio_state import RadioState, VfoSlotState
from rigplane.core.radio_transport import RadioTransport, control_transport_of
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.tx_target import KnownTxTarget, TxTarget, UnknownTxTarget
from rigplane.core.types import CivFrame
from rigplane.rigctld.contract import RigctldCommand, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.runtime.radio import IcomRadio
from rigplane.tci_adapter.notifier import project_state
from rigplane.testing.timing import VirtualClock
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SelectVfo
from rigplane.web.runtime_helpers import build_public_state_payload_from_snapshot
from rigplane.web.server import WebServer
from rigplane_testkit.icom import MockIcomRadio
from rigplane_testkit.transmit_side import TransmitRule

from _g7250_absolute_profile import absolute_g7250  # MOR-4565


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7300", "IC-705", "G7250"])
@pytest.mark.parametrize("selection", ["panel", "split", "web", "sdk", "rigctld"])
async def test_relative_vfo_follows_selection_without_naming_it(
    model: str, selection: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio = (
        XieguSerialRadio(device="/dev/null", model=model)
        if model == "G7250"
        else IcomRadio("127.0.0.1", model=model)
    )
    assert radio.profile.vfo_readback_for_transport(control_transport_of(radio)) == (
        "selected_unselected"
    )
    assert await radio.get_vfo_slot() is None
    acquisition = radio.profile.state_acquisition
    assert acquisition is not None
    reads_split = acquisition.capability_for(
        FieldPath.global_("tx_state", "split")
    ).can_poll
    sim = MockIcomRadio(
        radio_addr=radio.profile.civ_addr,
        vfo_ab=True,
        stateful_ptt=True,
    )
    sim._unselected_mode = 0x00  # LSB
    store = radio.state_store
    poller = RadioPoller(
        radio, CommandQueue(), radio_state=radio.radio_state, state_store=store
    )
    sent: list[bytes] = []
    transport = SimpleNamespace(send_tracked=AsyncMock())

    async def receive(reply: CivFrame) -> None:
        await radio._civ_runtime._route_civ_frame(reply, generation=radio._civ_epoch)

    async def exchange(
        frame: bytes, *, wait_response: bool = True, **_kwargs: object
    ) -> CivFrame | None:
        body = frame[4:-1]
        sent.append(body)
        await radio._civ_runtime._send_ptt_accounted(
            transport, frame, parse_civ_frame(frame), frame
        )
        raw = sim._dispatch_civ(body[0], body[1:], frame[3])
        if raw is None:
            return None
        reply = parse_civ_frame(raw)
        if wait_response:
            await receive(reply)
            return reply
        return None

    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    monkeypatch.setattr(radio, "_send_civ_raw", exchange)

    monkeypatch.setattr(type(radio), "radio_ready", property(lambda _: True))
    monkeypatch.setattr(type(radio), "connected", property(lambda _: True))
    handler = RigctldHandler(radio, RigctldConfig(), state_store=store)

    async def poll_pair() -> None:
        for side in (0, 1):
            for command in (0x25, 0x26):
                raw = sim._dispatch_civ(command, bytes([side]), 0xE0)
                assert raw is not None
                await receive(parse_civ_frame(raw))

    async def check_readings() -> None:
        main = build_public_state_payload_from_snapshot(
            store.snapshot(), radio=radio, receiver_count=1
        )["main"]
        rx = radio.radio_state.main
        assert main["activeSlot"] is rx.active_slot is None
        assert await radio.get_vfo_slot() is None
        assert main["freqHz"] == rx.freq == sim._frequency
        assert main["mode"] == rx.mode
        assert main["unselectedVfo"]["freqHz"] == sim._unselected_frequency
        assert rx.unselected_vfo.freq_hz == sim._unselected_frequency
        assert main["vfoA"]["freqHz"] is main["vfoB"]["freqHz"] is None
        assert str(FieldPath.active_slot("0")) not in store.snapshot().as_dict()
        assert not any(".slot." in str(f.path) for f in store.snapshot().fields)
        vfo = await handler._cmd_get_vfo(RigctldCommand("v", "get_vfo"))
        assert vfo.values == ["currVFO"]
        freq = await handler._cmd_get_freq(RigctldCommand("f", "get_freq"))
        assert freq.values == [str(sim._frequency)]
        mode = await handler._cmd_get_mode(RigctldCommand("m", "get_mode"))
        assert mode.values[0] == rx.mode
        # No fallback getters: both TCI channels must come from the role paths.
        tci = await project_state(SimpleNamespace(), store)
        assert (tci.freq_a, tci.freq_b) == (sim._frequency, sim._unselected_frequency)

    await radio.send_civ(0x1C, sub=0x00)
    await radio.send_civ(0x0F)
    await poller.select_vfo_a_on_connect(read_only=False)
    assert b"\x07\x00" in sent
    await poll_pair()
    await check_readings()
    poller._publish_tx_target()
    sent.clear()
    if selection == "split":
        sim._split_on = True
        await radio.send_civ(0x0F)
    if selection == "web":
        await poller._execute(SelectVfo("B"))
    elif selection == "sdk":
        await radio.set_vfo_slot("B")
    elif selection == "rigctld":
        await handler._cmd_set_vfo(
            RigctldCommand("V", "set_vfo", ("VFOB",), is_set=True)
        )
    else:
        sim._swap_selected_unselected()
        sim._selected_vfo_letter = "B"
        sim._frequency += 1000
    assert sim._selected_vfo_letter == "B"
    if selection in ("sdk", "rigctld"):
        assert radio.radio_state.main.freq == 0
        assert "receiver.0.active.freq_mode.freq_hz" not in store.snapshot().as_dict()
        assert "global.tx_state.tx_target" not in store.snapshot().as_dict()
    await poll_pair()
    await check_readings()
    assert radio.radio_state.main.mode == "LSB"
    if selection in ("panel", "split"):
        assert all(body[0] != 0x07 for body in sent)
    if selection == "split":
        if reads_split:
            assert poller._compute_tx_target() == KnownTxTarget(
                "MAIN", None, sim._unselected_frequency
            )
        sim._split_on = False
        await radio.send_civ(0x0F)
        await poll_pair()
        await check_readings()
    if reads_split:
        assert poller._compute_tx_target() == KnownTxTarget(
            "MAIN", None, sim._frequency
        )
    sim._unselected_frequency = sim._frequency
    sim._unselected_mode = sim._mode
    await poll_pair()
    await check_readings()
    radio._forget_selection()
    assert radio.radio_state.main.freq == 0
    assert radio.radio_state.main.unselected_vfo.freq_hz == 0
    assert await radio.get_vfo_slot() is None


def test_relative_receiver_roundtrip_does_not_use_cached_a() -> None:
    state = RadioState()
    rx = state.main
    rx.active_slot = None
    rx.vfo_a = VfoSlotState(freq_hz=7_100_000, mode="LSB")
    rx.freq = 14_200_000
    rx.mode = "CW"
    rx.unselected_vfo = VfoSlotState(freq_hz=21_300_000, mode="USB")
    payload = state.to_dict()["main"]
    assert isinstance(payload, dict)
    restored = RadioState._receiver_from_dict(payload)
    assert restored.active_slot is None
    assert (restored.freq, restored.mode) == (14_200_000, "CW")
    assert restored.vfo_a == rx.vfo_a
    assert restored.unselected_vfo == rx.unselected_vfo


@pytest.mark.asyncio
async def test_absolute_frequency_reads_remain_addressed_by_letter() -> None:
    # MOR-4565: no shipped G7250 link is absolute, so this covers the path on the synthetic profile.
    radio = IcomRadio("127.0.0.1", model="G7250", profile=absolute_g7250())
    sim = MockIcomRadio(
        radio_addr=radio.profile.civ_addr, vfo_ab=True, absolute_vfo_selectors=True
    )
    for selected in ("A", "B"):
        if selected == "B":
            sim._swap_selected_unselected()
            sim._selected_vfo_letter = selected
        for side, slot in enumerate(("A", "B")):
            raw = sim._dispatch_civ(0x25, bytes([side]), 0xE0)
            assert raw is not None
            await radio._civ_runtime._route_civ_frame(
                parse_civ_frame(raw), generation=radio._civ_epoch
            )
            path = FieldPath.vfo_slot("0", slot, "freq_mode", "freq_hz")
            assert radio.state_store.field(path).value == (
                sim._frequency if slot == selected else sim._unselected_frequency
            )


class _HttpWriter:
    """Minimal asyncio.StreamWriter stand-in that captures response bytes."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


def _http_json_body(writer: _HttpWriter) -> dict[str, Any]:
    text = writer.buffer.decode("ascii", errors="replace")
    body_start = text.index("\r\n\r\n") + 4
    return json.loads(text[body_start:])


@pytest.mark.asyncio
async def test_g7250_vfo_readback_follows_live_transport_in_server_responses() -> None:
    """The G7250 vfoReadback follows the live transport in real responses.

    USB serial reads the selected/unselected VFO while LAN reads absolute
    A/B frequencies, so the VFO presentation and selector availability
    differ per link. Both HTTP documents must publish the effective value
    for the backend actually attached.
    """
    lan = IcomRadio("127.0.0.1", model="G7250")
    usb = XieguSerialRadio(device="/dev/null", model="G7250")
    assert control_transport_of(lan) is RadioTransport.LAN
    assert control_transport_of(usb) is RadioTransport.SERIAL
    for radio, expected in (
        (lan, "none"),
        (usb, "selected_unselected"),
    ):
        server = WebServer(radio)
        info_writer = _HttpWriter()
        await server._serve_info(info_writer)  # noqa: SLF001
        info = _http_json_body(info_writer)
        assert info["capabilities"]["vfoReadback"] == expected
        caps_writer = _HttpWriter()
        await server._serve_capabilities(caps_writer)  # noqa: SLF001
        assert _http_json_body(caps_writer)["vfoReadback"] == expected


_USB_SERIAL_BY_PROFILE = {
    "IC-7300": Ic7300SerialRadio,
    "IC-705": Ic705SerialRadio,
    "G7250": XieguSerialRadio,
}
_UNKNOWN_LETTER_USB_MODELS = ["IC-7300", "IC-705", "G7250"]

# get_split is declared in rigs/ic7300.toml and rigs/ic705.toml; rigs/g7250.toml
# declares set_split only (the G7250 sets 0x0F but reads none, MOR-5463), so only
# the first two can ever supply the split input of the TX-target derivation.
_SPLIT_READBACK_BY_PROFILE = {"IC-7300": True, "IC-705": True, "G7250": False}

# Stated setting for a single-receiver A/B radio, not measured on a radio here:
# the selected VFO transmits with Split off, the other one with Split on.
_SINGLE_RX_TX_RULE = TransmitRule(split_off="MAIN", split_on="MAIN_UNSELECTED")


@asynccontextmanager
async def _unknown_letter_usb_session(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SimpleNamespace]:
    """A USB-serial radio of *model* against MockIcomRadio CI-V frames.

    The exchange harness of test_relative_vfo_follows_selection_without_naming_it,
    but every radio here is a USB-serial backend (control transport SERIAL, so the
    VFO letter stays unknown on all three profiles) and the simulator records
    key-downs, so rigctld keying and the published transmit frequency can be
    checked with the letter unknown.
    """
    radio = _USB_SERIAL_BY_PROFILE[model](device="/dev/null", model=model)
    assert control_transport_of(radio) is RadioTransport.SERIAL
    assert radio.profile.vfo_readback_for_transport(control_transport_of(radio)) == (
        "selected_unselected"
    )
    assert await radio.get_vfo_slot() is None
    sim = MockIcomRadio(
        radio_addr=radio.profile.civ_addr,
        vfo_ab=True,
        stateful_ptt=True,
        transmit_rule=_SINGLE_RX_TX_RULE,
    )
    sim._unselected_mode = 0x00  # LSB
    store = radio.state_store
    poller = RadioPoller(
        radio, CommandQueue(), radio_state=radio.radio_state, state_store=store
    )
    sent: list[bytes] = []
    transport = SimpleNamespace(send_tracked=AsyncMock())

    async def receive(reply: CivFrame) -> None:
        await radio._civ_runtime._route_civ_frame(reply, generation=radio._civ_epoch)

    async def exchange(
        frame: bytes, *, wait_response: bool = True, **_kwargs: object
    ) -> CivFrame | None:
        body = frame[4:-1]
        sent.append(body)
        await radio._civ_runtime._send_ptt_accounted(
            transport, frame, parse_civ_frame(frame), frame
        )
        raw = sim._dispatch_civ(body[0], body[1:], frame[3])
        if raw is None:
            return None
        reply = parse_civ_frame(raw)
        if wait_response:
            await receive(reply)
            return reply
        return None

    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    monkeypatch.setattr(radio, "_send_civ_raw", exchange)
    monkeypatch.setattr(type(radio), "radio_ready", property(lambda _: True))
    monkeypatch.setattr(type(radio), "connected", property(lambda _: True))
    handler = RigctldHandler(radio, RigctldConfig(), state_store=store)

    async def poll_pair() -> None:
        for side in (0, 1):
            for command in (0x25, 0x26):
                raw = sim._dispatch_civ(command, bytes([side]), 0xE0)
                assert raw is not None
                await receive(parse_civ_frame(raw))

    await radio.send_civ(0x1C, sub=0x00)
    await radio.send_civ(0x0F)
    await poller.select_vfo_a_on_connect(read_only=False)
    assert b"\x07\x00" in sent
    await poll_pair()
    yield SimpleNamespace(
        radio=radio,
        sim=sim,
        poller=poller,
        handler=handler,
        store=store,
        sent=sent,
        poll_pair=poll_pair,
    )


def _rigctld(
    short: str, long: str, args: tuple[str, ...] = (), *, is_set: bool = False
) -> RigctldCommand:
    return RigctldCommand(short, long, args, is_set=is_set)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", _UNKNOWN_LETTER_USB_MODELS)
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("selected", ["A", "B"])
async def test_rigctld_keying_with_unknown_vfo_letter(
    model: str, split: bool, selected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S/I/T/t keying while the VFO letter stays unknown (MOR-6630).

    Split off and on, with VFO A or B selected on the radio: the set-split,
    set-split-frequency and key-down writes are accepted (RPRT 0, never a new
    EVFO/ERJCTED refusal for the unknown letter), nothing on the wire selects
    or writes the other VFO, and afterwards ``i`` names the unselected VFO's
    frequency and ``f`` the selected one — each what the radio holds.
    """
    async with _unknown_letter_usb_session(model, monkeypatch) as fix:
        radio, sim, handler = fix.radio, fix.sim, fix.handler
        if selected == "B":
            sim._swap_selected_unselected()
            sim._selected_vfo_letter = "B"
        assert sim._selected_vfo_letter == selected
        await fix.poll_pair()
        # A polling client's PTT read first: known RX, so the DEFER-gated
        # split write below is judged on the unknown letter, not on RF truth.
        await radio.send_civ(0x1C, sub=0x00)
        mark = len(fix.sent)
        keys_before = len(sim.key_downs)

        split_args = ("1", "VFOB") if split else ("0", "VFOA")
        set_split = await handler.execute(
            _rigctld("S", "set_split_vfo", split_args, is_set=True)
        )
        assert set_split.ok
        assert sim.split_on is split

        tx_hz = 7_150_000
        set_tx = await handler.execute(
            _rigctld("I", "set_split_freq", (str(tx_hz),), is_set=True)
        )
        assert set_tx.ok
        assert sim._unselected_frequency == tx_hz

        key = await handler.execute(_rigctld("T", "set_ptt", ("1",), is_set=True))
        assert key.ok
        assert sim.ptt_on
        assert len(sim.key_downs) == keys_before + 1
        await radio.send_civ(0x1C, sub=0x00)
        get_ptt = await handler.execute(_rigctld("t", "get_ptt"))
        assert get_ptt.values == ["1"]

        unkey = await handler.execute(_rigctld("T", "set_ptt", ("0",), is_set=True))
        assert unkey.ok
        assert not sim.ptt_on
        await radio.send_civ(0x1C, sub=0x00)
        get_ptt = await handler.execute(_rigctld("t", "get_ptt"))
        assert get_ptt.values == ["0"]

        get_split_freq = await handler.execute(_rigctld("i", "get_split_freq"))
        assert get_split_freq.values == [str(tx_hz)]
        get_freq = await handler.execute(_rigctld("f", "get_freq"))
        assert get_freq.values == [str(sim._frequency)]
        assert (await handler.execute(_rigctld("v", "get_vfo"))).values == ["currVFO"]
        assert await radio.get_vfo_slot() is None

        # Nothing on the wire named the other VFO: no 07 select left the keying
        # sequence and the radio's own selection never moved.
        keying = fix.sent[mark:]
        assert all(body[0] != 0x07 for body in keying)
        assert sim._selected_vfo_letter == selected
        keyed = sim.key_downs[-1]
        assert keyed.receiver == ("MAIN_UNSELECTED" if split else "MAIN")
        assert keyed.frequency_hz == (tx_hz if split else sim._frequency)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", _UNKNOWN_LETTER_USB_MODELS)
@pytest.mark.parametrize("selected", ["A", "B"])
@pytest.mark.parametrize("split", [False, True])
async def test_published_transmit_frequency_matches_key_down(
    model: str, selected: str, split: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The UI's transmit frequency is the frequency the radio transmits on.

    Split off and on, with VFO A or B selected on the radio while the letter
    stays unknown to Core: the published txTarget names the selected VFO's
    frequency split-off and the unselected VFO's split-on — the frequency a
    key-down transmits on.
    """
    async with _unknown_letter_usb_session(model, monkeypatch) as fix:
        radio, sim, poller, store = fix.radio, fix.sim, fix.poller, fix.store
        sim._frequency = 14_200_000
        sim._unselected_frequency = 7_100_000
        if selected == "B":
            sim._swap_selected_unselected()
            sim._selected_vfo_letter = "B"
        assert sim._selected_vfo_letter == selected
        await fix.poll_pair()
        await radio.set_split(split)
        await radio.send_civ(0x0F)
        await fix.poll_pair()
        poller._publish_tx_target()

        acquisition = radio.profile.state_acquisition
        assert acquisition is not None
        reads_split = acquisition.capability_for(
            FieldPath.global_("tx_state", "split")
        ).can_poll
        assert reads_split == _SPLIT_READBACK_BY_PROFILE[model]
        expected_tx_hz = sim._unselected_frequency if split else sim._frequency

        payload = build_public_state_payload_from_snapshot(
            store.snapshot(), radio=radio, receiver_count=1
        )
        if reads_split:
            assert poller._compute_tx_target() == KnownTxTarget(
                "MAIN", None, expected_tx_hz
            )
            assert payload["txTarget"] == {
                "status": "known",
                "receiver": "MAIN",
                "slot": None,
                "frequencyHz": expected_tx_hz,
            }
        else:
            # The G7250 profile declares no split read, so the derivation has
            # no source (MOR-5463): unknown, never a guessed frequency.
            assert poller._compute_tx_target() == UnknownTxTarget(reason="unsupported")
            assert payload["txTarget"] == {
                "status": "unknown",
                "reason": "unsupported",
            }

        keys_before = len(sim.key_downs)
        await radio.set_ptt(True)
        assert sim.ptt_on
        await radio.set_ptt(False)
        assert not sim.ptt_on
        assert len(sim.key_downs) == keys_before + 1
        keyed = sim.key_downs[-1]
        assert keyed.receiver == ("MAIN_UNSELECTED" if split else "MAIN")
        assert keyed.frequency_hz == expected_tx_hz
        assert sim._selected_vfo_letter == selected


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7300", "IC-705"])
@pytest.mark.parametrize("selected", ["A", "B"])
async def test_rigctld_split_write_publishes_fresh_tx_target(
    model: str, selected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-7029: after rigctld ``S`` the target is unknown until a 0F reply.

    The write drops the old split reading and the discard event publishes
    unknown at once through the live refresh path — the same callback the
    server registers in production. The next ordinary 0F poll re-observes
    the accepted value. ``s`` answers from its own live read throughout,
    never from the dropped observation, and each key-down lands on the
    published frequency once it is known again.
    """
    async with _unknown_letter_usb_session(model, monkeypatch) as fix:
        radio, sim, poller, handler, store = (
            fix.radio,
            fix.sim,
            fix.poller,
            fix.handler,
            fix.store,
        )
        radio.set_state_change_callback(
            lambda name, data: (
                poller.refresh_relative_tx_target(data.get("paths", []))
                if name == "state_store_changed"
                else None
            )
        )
        sim._frequency = 14_200_000
        sim._unselected_frequency = 7_100_000
        if selected == "B":
            sim._swap_selected_unselected()
            sim._selected_vfo_letter = "B"
        assert sim._selected_vfo_letter == selected
        await fix.poll_pair()
        await radio.send_civ(0x0F)
        assert poller._compute_tx_target() == KnownTxTarget(
            "MAIN", None, sim._frequency
        )
        for on in (True, False):
            await radio.send_civ(0x1C, sub=0x00)
            args = ("1", "VFOB") if on else ("0", "VFOA")
            set_split = await handler.execute(
                _rigctld("S", "set_split_vfo", args, is_set=True)
            )
            assert set_split.ok
            assert sim.split_on is on
            # No poll_pair and no send_civ(0x0F) here: the discard event
            # alone publishes unknown through the live refresh path.
            assert poller._compute_tx_target() == UnknownTxTarget(reason="not-observed")
            payload = build_public_state_payload_from_snapshot(
                store.snapshot(), radio=radio, receiver_count=1
            )
            assert payload["txTarget"] == {
                "status": "unknown",
                "reason": "not-observed",
            }
            # WSJT-X asks at once: the live 0F read answers the accepted
            # value even though the stored observation was dropped.
            get_split = await handler.execute(_rigctld("s", "get_split_vfo"))
            assert get_split.values == [str(int(on)), args[1]]
            # The next ordinary 0F poll re-observes the new value.
            await radio.send_civ(0x0F)
            expected_hz = sim._unselected_frequency if on else sim._frequency
            assert poller._compute_tx_target() == KnownTxTarget(
                "MAIN", None, expected_hz
            )
            payload = build_public_state_payload_from_snapshot(
                store.snapshot(), radio=radio, receiver_count=1
            )
            assert payload["txTarget"] == {
                "status": "known",
                "receiver": "MAIN",
                "slot": None,
                "frequencyHz": expected_hz,
            }
            keys_before = len(sim.key_downs)
            await radio.set_ptt(True)
            await radio.set_ptt(False)
            assert len(sim.key_downs) == keys_before + 1
            assert sim.key_downs[-1].frequency_hz == expected_hz
            assert sim._selected_vfo_letter == selected


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7300", "IC-705"])
async def test_split_write_with_unanswered_readback_gives_unknown(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-7029: with 0F unanswered the write still lands, target unknown.

    The write holds no read, so a dead 0F cannot fail it; the discard event
    publishes unknown through the live refresh path, never the old value.
    The unknown stands while 0F stays dead and heals on the next reply.
    """
    async with _unknown_letter_usb_session(model, monkeypatch) as fix:
        radio, sim, poller, handler, store = (
            fix.radio,
            fix.sim,
            fix.poller,
            fix.handler,
            fix.store,
        )
        radio.set_state_change_callback(
            lambda name, data: (
                poller.refresh_relative_tx_target(data.get("paths", []))
                if name == "state_store_changed"
                else None
            )
        )
        sim._frequency = 14_200_000
        sim._unselected_frequency = 7_100_000
        await fix.poll_pair()
        await radio.send_civ(0x0F)
        assert poller._compute_tx_target() == KnownTxTarget(
            "MAIN", None, sim._frequency
        )
        orig_dispatch = sim._dispatch_civ

        def _drop_split_get(cmd: int, payload: bytes, frm: int) -> bytes | None:
            if cmd == 0x0F and payload == b"":
                return None
            return orig_dispatch(cmd, payload, frm)

        sim._dispatch_civ = _drop_split_get  # type: ignore[method-assign]
        try:
            await radio.send_civ(0x1C, sub=0x00)
            set_split = await handler.execute(
                _rigctld("S", "set_split_vfo", ("1", "VFOB"), is_set=True)
            )
            assert set_split.ok
            assert sim.split_on is True
            assert poller._compute_tx_target() == UnknownTxTarget(reason="not-observed")
            payload = build_public_state_payload_from_snapshot(
                store.snapshot(), radio=radio, receiver_count=1
            )
            assert payload["txTarget"] == {
                "status": "unknown",
                "reason": "not-observed",
            }
            # While 0F stays dead the target stays unknown, not stale-known.
            await fix.poll_pair()
            assert poller._compute_tx_target() == UnknownTxTarget(reason="not-observed")
        finally:
            sim._dispatch_civ = orig_dispatch  # type: ignore[method-assign]
        await radio.send_civ(0x0F)
        assert poller._compute_tx_target() == KnownTxTarget(
            "MAIN", None, sim._unselected_frequency
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("shift_code", [0x11, 0x12], ids=["DUP-", "DUP+"])
async def test_repeater_shift_dup_gives_unknown_tx_target(
    shift_code: int,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    """MOR-7029: RX publishes as TX only under a fresh simplex reading.

    A missing or stale shift fails closed like any other input, and a
    fresh DUP- / DUP+ contradicts instead of publishing RX. Every row
    publishes through the live refresh path, never by hand. Each DUP
    transition records every target the refresh recomputes and asserts
    none of them is a known frequency: without the one-batch 0F apply,
    the split half notifies first and the stale simplex combination
    publishes RX as the transmit frequency before the shift half
    corrects it.
    """
    async with _unknown_letter_usb_session("IC-705", monkeypatch) as fix:
        radio, sim, poller, store = fix.radio, fix.sim, fix.poller, fix.store
        recomputed: list[TxTarget] = []

        def _on_change(name: str, data: dict[str, Any]) -> None:
            if name != "state_store_changed":
                return
            poller.refresh_relative_tx_target(data.get("paths", []))
            recomputed.append(poller._compute_tx_target())

        radio.set_state_change_callback(_on_change)
        sim._frequency = 14_200_000
        sim._unselected_frequency = 7_100_000
        await fix.poll_pair()
        await radio.send_civ(0x0F)
        assert poller._compute_tx_target() == KnownTxTarget(
            "MAIN", None, sim._frequency
        )
        shift_path = FieldPath.receiver("0", "operator_controls", "repeater_shift")
        shift_alias = shift_path.receiver_alias
        assert shift_alias is not None

        async def inject_0f(data_byte: int) -> None:
            raw = build_civ_frame(
                0xE0, radio.profile.civ_addr, 0x0F, data=bytes([data_byte])
            )
            await radio._civ_runtime._route_civ_frame(
                parse_civ_frame(raw), generation=radio._civ_epoch
            )

        # An absent shift fails closed, like any other missing input.
        store.discard([shift_path, shift_alias])
        poller.refresh_relative_tx_target([str(shift_path), str(shift_alias)])
        assert poller._compute_tx_target() == UnknownTxTarget(reason="not-observed")
        payload = build_public_state_payload_from_snapshot(
            store.snapshot(), radio=radio, receiver_count=1
        )
        assert payload["txTarget"] == {
            "status": "unknown",
            "reason": "not-observed",
        }
        # A stale shift fails closed too, while split and TX stay fresh.
        await radio.send_civ(0x0F)
        store.apply(
            Observation(
                path=shift_path,
                value=0,
                source=SourceMetadata(source="test", provider="test"),
                timestamp_monotonic=virtual_clock.now - 60.0,
                max_age=1.0,
                provider_generation=store.provider_generation,
            )
        )
        store.mark_stale_due(now=virtual_clock.now)
        poller.refresh_relative_tx_target([str(shift_path)])
        assert poller._compute_tx_target() == UnknownTxTarget(reason="stale")
        payload = build_public_state_payload_from_snapshot(
            store.snapshot(), radio=radio, receiver_count=1
        )
        assert payload["txTarget"] == {
            "status": "unknown",
            "reason": "stale",
        }
        await radio.send_civ(0x0F)
        assert poller._compute_tx_target() == KnownTxTarget(
            "MAIN", None, sim._frequency
        )
        # Simplex -> DUP-: one 0F reply notifies once, so the only target
        # the transition recomputes is the contradiction, never RX as TX.
        del recomputed[:]
        await inject_0f(shift_code)
        assert len(recomputed) == 1
        assert not any(isinstance(t, KnownTxTarget) for t in recomputed)
        assert poller._compute_tx_target() == UnknownTxTarget(reason="contradiction")
        payload = build_public_state_payload_from_snapshot(
            store.snapshot(), radio=radio, receiver_count=1
        )
        assert payload["txTarget"] == {
            "status": "unknown",
            "reason": "contradiction",
        }
        # Split ON -> DUP-: the split half must not combine with the old
        # simplex reading and publish RX as the transmit frequency first.
        sim._split_on = True
        await radio.send_civ(0x0F)
        assert poller._compute_tx_target() == KnownTxTarget(
            "MAIN", None, sim._unselected_frequency
        )
        del recomputed[:]
        await inject_0f(shift_code)
        assert len(recomputed) == 1
        assert not any(isinstance(t, KnownTxTarget) for t in recomputed)
        assert poller._compute_tx_target() == UnknownTxTarget(reason="contradiction")
        payload = build_public_state_payload_from_snapshot(
            store.snapshot(), radio=radio, receiver_count=1
        )
        assert payload["txTarget"] == {
            "status": "unknown",
            "reason": "contradiction",
        }
        await inject_0f(0x00)
        assert poller._compute_tx_target() == KnownTxTarget(
            "MAIN", None, sim._frequency
        )

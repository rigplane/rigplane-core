"""A front-panel VFO selection must not leave a false A/B binding in web state."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.ic705.serial import XieguSerialRadio
from rigplane.commands import parse_civ_frame
from rigplane.core.radio_state import RadioState, VfoSlotState
from rigplane.core.radio_transport import RadioTransport, control_transport_of
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.tx_target import KnownTxTarget
from rigplane.core.types import CivFrame
from rigplane.rigctld.contract import RigctldCommand, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.runtime.radio import IcomRadio
from rigplane.tci_adapter.notifier import project_state
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SelectVfo
from rigplane.web.runtime_helpers import build_public_state_payload_from_snapshot
from rigplane.web.server import WebServer
from rigplane_testkit.icom import MockIcomRadio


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
            transport, frame, parse_civ_frame(frame)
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
    radio = IcomRadio("127.0.0.1", model="G7250")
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

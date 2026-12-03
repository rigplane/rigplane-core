"""MOR-5291: one CI-V A/B path with profile-declared selector meanings."""

from __future__ import annotations

import asyncio
from itertools import permutations
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.commands.commander import IcomCommander
from rigplane.core.exceptions import CommandError, StaleBeforeWireError
from rigplane.commands.commander import Priority
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
)
from rigplane.core.tx_target import UnknownTxTarget
from rigplane.core.types import bcd_decode, bcd_encode
from rigplane.core.types import Mode
from rigplane.profiles import get_radio_profile
from rigplane.profiles.rig_loader import load_rig, RigLoadError
from rigplane.runtime._state_queries import acquisition_query_resolver_for_profile
from rigplane.runtime.radio import IcomRadio
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SelectVfo, SetFreq
from rigplane.web.server import WebServer
from rigplane.testing.timing import VirtualClock

from rigplane_testkit.serial import CivSerialFake
from serial_stub import SplitIcomTransport

# Trimmed from the receive-only G7250 LAN capture, 2026-12-03,
# Scope frames omitted; 03 is from the subsequent selected-frequency probe.
# Keep the A reply AFTER B select.
CAPTURE = (
    ("c2r", "fefea0e00701fd"),
    ("r2c", "fefee0a00701fd"),
    ("c2r", "fefea0e02500fd"),
    ("r2c", "fefee0a025000080270700fd"),
    ("c2r", "fefea0e02600fd"),
    ("r2c", "fefee0a02600000001fd"),
    ("c2r", "fefea0e02501fd"),
    ("r2c", "fefee0a025010040241400fd"),
    ("c2r", "fefea0e02601fd"),
    ("r2c", "fefee0a02601000001fd"),
    ("c2r", "fefea0e003fd"),
    ("r2c", "fefee0a0030040241400fd"),
)


class VfoPeer(SplitIcomTransport):
    """In-memory wire; no socket or physical radio."""

    def __init__(self, radio: IcomRadio) -> None:
        super().__init__(selected="A")
        self.radio = radio
        self.bodies: list[bytes] = []
        self.frequencies = {"A": 7_278_000, "B": 14_244_000}

    async def send_tracked(self, packet: bytes, *, is_current=None) -> None:
        if is_current is not None and not is_current():
            raise CommandError("stale command")
        request = parse_civ_frame(packet[packet.rindex(b"\xfe\xfe") :])
        command, data = request.command, request.data
        self.bodies.append(bytes([command]) + data)
        absolute = self.radio.profile.operating_frequency_from_03
        if command == 0x07:
            self.selected = "B" if data == b"\x01" else "A"
            reply = bytes([command]) + data if absolute else b"\xfb"
        elif command == 0x25:
            slot = (
                ("B" if data[0] else "A")
                if absolute
                else (
                    self.selected
                    if data[0] == 0
                    else ("A" if self.selected == "B" else "B")
                )
            )
            if len(data) == 6:
                self.frequencies[slot] = bcd_decode(data[1:])
                reply = b"\xfb"
            else:
                reply = bytes([command]) + data + bcd_encode(self.frequencies[slot])
        elif command == 0x03:
            reply = b"\x03" + bcd_encode(self.frequencies[self.selected])
        elif command == 0x26:
            if len(data) == 4:
                self.mode = data[1:]
                reply = b"\xfb"
            else:
                reply = bytes([command]) + data + getattr(self, "mode", b"\x00\x00\x01")
        elif command == 0x04:
            reply = b"\x04\x00\x01"
        elif command == 0x0F:
            reply = b"\x0f" + bytes([self.split])
        elif command == 0x1C:
            reply = b"\x1c\x00\x00"
        else:
            raise AssertionError(request)
        response = parse_civ_frame(
            build_civ_frame(0xE0, request.to_addr, reply[0], data=reply[1:])
        )
        await self.radio._civ_runtime._route_civ_frame(
            response, generation=self.radio._civ_epoch
        )


@pytest.fixture
async def pair(request):
    radio = IcomRadio("127.0.0.1", model=getattr(request, "param", "G7250"))
    wire = VfoPeer(radio)
    radio._connected = True
    radio._civ_transport = wire
    radio._civ_min_interval = 0
    poller = RadioPoller(radio, CommandQueue(), state_store=radio.state_store)
    try:
        yield radio, wire, poller
    finally:
        await radio._civ_runtime.stop_pump()
        radio._connected = False
        radio._civ_transport = None


ACTIVE = FieldPath.active("0", "freq_mode", "freq_hz")
BINDING = FieldPath.active_slot("0")
OTHER = FieldPath.unselected("0", "freq_mode", "freq_hz")


def value(radio, path):
    return radio.state_store.field(path).value


async def refresh(radio):
    for command, data in ((0x25, b"\x00"), (0x25, b"\x01"), (0x03, b"")):
        await radio.send_civ(command, data=data, wait_response=True)


@pytest.mark.parametrize("selection", ["unobserved", "equal", "contradictory"])
async def test_unknown_selection_still_publishes_operating_frequency(pair, selection):
    radio, wire, _ = pair
    server = WebServer(radio)
    if selection == "equal":
        wire.frequencies["B"] = wire.frequencies["A"]
        await refresh(radio)
    elif selection == "contradictory":
        await radio.send_civ(0x25, data=b"\x00", wait_response=True)
        await radio.send_civ(0x25, data=b"\x01", wait_response=True)
        wire.frequencies["A"] = 7_279_000
    await radio.send_civ(0x03, wait_response=True)

    state = server.build_public_state()
    assert state["main"]["freqHz"] == wire.frequencies["A"]
    assert state["fieldStatus"]["main.freqHz"]["observed"] is True
    assert state["fieldStatus"]["main.freqHz"]["freshness"] == "fresh"
    assert state["fieldStatus"]["main.activeSlot"]["observed"] is False
    assert not any(body[0] == 0x07 for body in wire.bodies)


async def test_slot_frequency_change_keeps_last_operating_frequency_published(pair):
    radio, wire, _ = pair
    server = WebServer(radio)
    await refresh(radio)
    wire.frequencies["A"] = 7_279_000
    await radio.send_civ(0x03, wait_response=True)
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)

    state = server.build_public_state()
    assert state["main"]["freqHz"] == 7_279_000
    assert state["fieldStatus"]["main.freqHz"]["observed"] is True
    assert state["fieldStatus"]["main.activeSlot"]["observed"] is False


async def test_connect_selection_publishes_03_before_returning(pair):
    radio, wire, poller = pair
    server = WebServer(radio)
    wire.selected = "B"
    await refresh(radio)
    await poller.select_vfo_a_on_connect(read_only=False)

    state = server.build_public_state()
    assert state["main"]["freqHz"] == wire.frequencies["A"]
    assert state["fieldStatus"]["main.freqHz"]["observed"] is True
    assert wire.bodies[-1] == b"\x03"


async def test_resetting_slot_identity_keeps_observed_operating_frequency(pair):
    radio, _, poller = pair
    server = WebServer(radio)
    await refresh(radio)
    before = radio.state_store.field(ACTIVE)
    poller.reset_vfo_session()

    state = server.build_public_state()
    assert state["main"]["freqHz"] == 7_278_000
    assert state["fieldStatus"]["main.freqHz"]["observed"] is True
    assert state["fieldStatus"]["main.activeSlot"]["observed"] is False
    assert radio.state_store.field(ACTIVE).last_observed_monotonic == (
        before.last_observed_monotonic
    )


async def test_absolute_frequency_readback_does_not_enable_tx_target_derivation(pair):
    radio, _, poller = pair
    server = WebServer(radio)
    await refresh(radio)
    await radio.send_civ(0x0F, wait_response=True)
    poller._publish_tx_target()

    state = server.build_public_state()
    assert state["main"]["freqHz"] == 7_278_000
    assert state["txTarget"] == {"status": "unknown", "reason": "unsupported"}


@pytest.fixture(params=[False, True], ids=["direct", "commander"])
async def write_pair(pair, request):
    radio, _, _ = pair
    if request.param:
        commander = IcomCommander(radio._civ_runtime.execute_civ_raw)
        commander.start()
        radio._commander = commander
    try:
        yield pair
    finally:
        if request.param:
            await commander.stop()
            radio._commander = None


@pytest.mark.timeout(10)
@pytest.mark.parametrize("order", tuple(permutations((0, 1, 2))))
async def test_staggered_first_poll_after_b_select_keeps_write_route(
    write_pair, monkeypatch, virtual_clock: VirtualClock, order
):
    from rigplane.runtime import _civ_rx

    radio, wire, poller = write_pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=virtual_clock)
    )
    await radio.set_vfo_slot("B")
    for _ in range(50):
        await virtual_clock.elapse(0.2)
        await radio.send_civ(0x03, wait_response=True)
    queries = ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01"))
    for index in order:
        command, data = queries[index]
        await virtual_clock.elapse(0.1)
        await radio.send_civ(command, data=data, wait_response=True)
    assert radio.radio_state.main.freq == 14_244_000
    await poller._execute(SetFreq(14_245_000))
    assert wire.frequencies == {"A": 7_278_000, "B": 14_245_000}


@pytest.mark.parametrize("slot", ["A", "B"])
async def test_repeated_writes_between_staggered_poll_answers(
    write_pair, monkeypatch, virtual_clock: VirtualClock, slot
):
    from rigplane.runtime import _civ_rx

    radio, wire, poller = write_pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=virtual_clock)
    )
    await radio.set_vfo_slot(slot)
    await refresh(radio)
    other = "B" if slot == "A" else "A"
    untouched = wire.frequencies[other]
    queries = ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01"))
    for index in range(60):
        virtual_clock.advance(10)
        command, data = queries[index % len(queries)]
        await radio.send_civ(command, data=data, wait_response=True)
        target = 7_278_000 + (index % 3) * 1_000
        await poller._execute(SetFreq(target))
        assert wire.frequencies == {slot: target, other: untouched}
    assert sum(body[0] == 0x25 and len(body) == 7 for body in wire.bodies) == 60
    assert not any(body[0] == 0x05 for body in wire.bodies)


async def test_unchanged_poll_answers_refresh_binding_individually(
    pair, monkeypatch, virtual_clock: VirtualClock
):
    from rigplane.runtime import _civ_rx

    radio, _, _ = pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=virtual_clock)
    )
    await refresh(radio)
    step = radio.state_store.field(BINDING).max_age * 0.4
    for _ in range(30):
        for command, data in ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01")):
            virtual_clock.advance(step)
            await radio.send_civ(command, data=data, wait_response=True)
            assert await radio.get_vfo_slot() == "A"


@pytest.mark.parametrize("missing", [b"\x03", b"\x25\x00", b"\x25\x01"])
async def test_write_requires_every_fresh_selection_answer(
    write_pair, monkeypatch, missing
):
    radio, wire, _ = write_pair
    await refresh(radio)
    execute = radio._civ_runtime._execute_civ_raw

    async def incomplete(frame, **kwargs):
        if frame[4:-1] == missing:
            return None
        return await execute(frame, **kwargs)

    monkeypatch.setattr(radio._civ_runtime, "_execute_civ_raw", incomplete)
    start = len(wire.bodies)
    with pytest.raises(CommandError, match="readback unavailable"):
        await radio.set_freq(7_279_000)
    assert all(len(body) <= 2 for body in wire.bodies[start:])
    assert wire.frequencies == {"A": 7_278_000, "B": 14_244_000}


async def test_fresh_contradiction_refuses_despite_cached_binding(
    write_pair, monkeypatch
):
    radio, wire, _ = write_pair
    await refresh(radio)
    execute = radio._civ_runtime._execute_civ_raw

    async def contradictory(frame, **kwargs):
        if frame[4:-1] == b"\x03":
            return parse_civ_frame(
                build_civ_frame(
                    0xE0, radio._radio_addr, 0x03, data=bcd_encode(7_100_000)
                )
            )
        return await execute(frame, **kwargs)

    monkeypatch.setattr(radio._civ_runtime, "_execute_civ_raw", contradictory)
    start = len(wire.bodies)
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.set_freq(7_279_000)
    assert all(len(body) <= 2 for body in wire.bodies[start:])


@pytest.mark.timeout(10)
async def test_commander_keeps_selection_reads_set_and_readback_together(
    pair, monkeypatch
):
    radio, wire, _ = pair
    entered = asyncio.Event()
    queued = asyncio.Event()
    send = wire.send_tracked

    async def hold_first_read(packet, **kwargs):
        if packet[packet.rindex(b"\xfe\xfe") + 4 : -1] == b"\x03":
            entered.set()
            await queued.wait()
        await send(packet, **kwargs)

    monkeypatch.setattr(wire, "send_tracked", hold_first_read)
    commander = IcomCommander(radio._civ_runtime.execute_civ_raw)
    commander.start()
    radio._commander = commander
    writing = asyncio.create_task(radio.set_freq(7_279_000))
    try:
        await entered.wait()
        await radio.send_civ(
            0x0F, wait_response=False, wait_dispatch=False, priority=Priority.BACKGROUND
        )
        queued.set()
        await writing
        await commander._queue.join()
        assert wire.bodies == [
            b"\x03",
            b"\x25\x00",
            b"\x25\x01",
            b"\x25\x00" + bcd_encode(7_279_000),
            b"\x25\x00",
            b"\x0f",
        ]
    finally:
        queued.set()
        writing.cancel()
        await asyncio.gather(writing, return_exceptions=True)
        await commander.stop()
        radio._commander = None


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "slot,freq", [("A", 7_279_000), ("A", 7_278_000), ("B", 14_245_000)]
)
@pytest.mark.parametrize("ack_in_send", [False, True])
async def test_polling_new_frequency_before_ack_does_not_fail_applied_write(
    write_pair, monkeypatch, slot, freq, ack_in_send, virtual_clock: VirtualClock
):
    from rigplane.runtime import _civ_rx

    radio, wire, poller = write_pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    wire.selected = slot
    if freq == 7_278_000:
        wire.frequencies["A"] = 7_279_000
    await refresh(radio)
    applied = asyncio.Event()
    release_ack = asyncio.Event()
    route = radio._civ_runtime._route_civ_frame
    pending_ack = []

    async def delayed_ack(frame, **kwargs):
        if frame.command == 0xFB:
            pending_ack.append((frame, kwargs))
            applied.set()
            if ack_in_send:
                await release_ack.wait()
            else:
                return
        await route(frame, **kwargs)

    monkeypatch.setattr(radio._civ_runtime, "_route_civ_frame", delayed_ack)
    writing = asyncio.create_task(poller._execute(SetFreq(freq)))
    try:
        await applied.wait()
        assert wire.frequencies[slot] == freq
        for command, data in ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01")):
            await virtual_clock.elapse(0.05)
            reply = (
                bytes([command]) + bcd_encode(wire.frequencies[slot])
                if command == 0x03
                else bytes([command])
                + data
                + bcd_encode(wire.frequencies["B" if data[0] else "A"])
            )
            await route(
                parse_civ_frame(
                    build_civ_frame(0xE0, radio._radio_addr, reply[0], data=reply[1:])
                ),
                generation=radio._civ_epoch,
            )
        release_ack.set()
        if not ack_in_send:
            frame, kwargs = pending_ack.pop()
            await route(frame, **kwargs)
        await writing
    finally:
        release_ack.set()
        writing.cancel()
        await asyncio.gather(writing, return_exceptions=True)
    assert wire.frequencies[slot] == freq


@pytest.mark.timeout(10)
async def test_stale_unchanged_slots_do_not_discard_new_operating_sample(
    write_pair, monkeypatch, virtual_clock: VirtualClock
):
    from rigplane.runtime import _civ_rx

    radio, wire, _ = write_pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=virtual_clock)
    )
    await refresh(radio)
    ttl = radio.state_store.field(ACTIVE).max_age
    await virtual_clock.elapse(ttl + 1)
    radio.state_store.mark_stale_due(now=virtual_clock())
    for command, data in ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01")):
        await virtual_clock.elapse(0.1)
        await radio.send_civ(command, data=data, wait_response=True)
    await radio.set_freq(7_279_000)
    assert wire.frequencies["A"] == 7_279_000


@pytest.mark.timeout(10)
async def test_selection_change_at_final_wire_guard_refuses_without_set(
    write_pair, monkeypatch
):
    radio, wire, _ = write_pair
    await refresh(radio)
    sent = list(wire.bodies)
    send = wire.send_tracked

    async def selection_moves_before_send(packet, *, is_current=None):
        body = packet[packet.rindex(b"\xfe\xfe") + 4 : -1]
        if body[0] != 0x25 or len(body) != 7:
            return await send(packet, is_current=is_current)
        with radio._vfo_selection_change():
            await send(packet, is_current=is_current)

    monkeypatch.setattr(wire, "send_tracked", selection_moves_before_send)
    with pytest.raises(StaleBeforeWireError):
        await radio.set_freq(7_279_000)
    assert wire.bodies[len(sent) :] == [b"\x03", b"\x25\x00", b"\x25\x01"]
    assert wire.frequencies == {"A": 7_278_000, "B": 14_244_000}


@pytest.mark.timeout(10)
async def test_retired_session_after_set_is_still_rejected(write_pair, monkeypatch):
    from rigplane.core.exceptions import ConnectionError

    radio, wire, _ = write_pair
    await refresh(radio)
    send = wire.send_tracked

    async def retire_after_send(packet, *, is_current=None):
        await send(packet, is_current=is_current)
        body = packet[packet.rindex(b"\xfe\xfe") + 4 : -1]
        if body[0] == 0x25 and len(body) == 7:
            radio._civ_epoch += 1

    monkeypatch.setattr(wire, "send_tracked", retire_after_send)
    with pytest.raises(ConnectionError, match="retired session"):
        await radio.set_freq(7_279_000)
    assert wire.frequencies["A"] == 7_279_000


async def test_capture_b_selected_never_publishes_a_as_current(pair):
    radio, wire, poller = pair

    published = []

    def on_state_change(name, data):
        if name != "state_store_changed":
            return
        try:
            current = value(radio, ACTIVE)
        except KeyError:
            return
        published.append((current, radio.radio_state.main.freq))

    radio._on_state_change = on_state_change
    await radio.set_vfo_slot("B")
    assert wire.bodies == [b"\x07\x01"]
    assert value(radio, BINDING) == "B"
    for direction, hex_frame in CAPTURE[2:]:
        if direction != "r2c":
            continue
        await radio._civ_runtime._route_civ_frame(
            parse_civ_frame(bytes.fromhex(hex_frame)), generation=radio._civ_epoch
        )
        try:
            current = value(radio, ACTIVE)
        except KeyError:
            continue
        assert current == 14_244_000
        assert radio.radio_state.main.freq == 14_244_000
    assert published
    assert set(published) == {(14_244_000, 14_244_000)}
    assert value(radio, ACTIVE) == 14_244_000
    assert value(radio, BINDING) == "B"
    assert value(radio, OTHER) == 7_278_000
    for slot in ("A", "B"):
        assert (
            value(radio, FieldPath.vfo_slot("0", slot, "freq_mode", "freq_hz"))
            == wire.frequencies[slot]
        )
    await radio.send_civ(0x0F, wait_response=True)
    assert poller._compute_tx_target() == UnknownTxTarget(reason="unsupported")


async def test_front_panel_switch_is_followed_without_core_select(pair):
    radio, wire, poller = pair
    await refresh(radio)
    assert value(radio, BINDING) == "A"
    published = []

    def on_state_change(name, data):
        if name != "state_store_changed":
            return
        try:
            current = value(radio, ACTIVE)
        except KeyError:
            return
        published.append((current, radio.radio_state.main.freq))

    radio._on_state_change = on_state_change
    wire.selected = "B"
    await radio.send_civ(0x03, wait_response=True)
    assert published
    assert set(published) == {(14_244_000, 14_244_000)}
    assert value(radio, ACTIVE) == 14_244_000
    with pytest.raises(KeyError):
        value(radio, BINDING)
    assert isinstance(poller._compute_tx_target(), UnknownTxTarget)
    await refresh(radio)
    assert value(radio, BINDING) == "B"
    assert value(radio, OTHER) == 7_278_000
    assert not any(body[0] == 0x07 for body in wire.bodies)


@pytest.mark.parametrize("known", [None, "A", "B"])
async def test_equal_frequencies_keep_only_last_known_slot(pair, known):
    radio, wire, _ = pair
    if known:
        await radio.set_vfo_slot(known)
    wire.frequencies["B"] = wire.frequencies["A"]
    await refresh(radio)
    assert value(radio, ACTIVE) == 7_278_000
    if known:
        assert await radio.get_vfo_slot() == known
        await radio.set_freq(7_279_000)
        assert wire.frequencies[known] == 7_279_000
    else:
        with pytest.raises(CommandError, match="selection is unknown"):
            await radio.set_freq(7_279_000)
        assert all(body[0] != 0x05 and len(body) <= 2 for body in wire.bodies)


async def test_equal_frequencies_preserve_last_passively_resolved_slot(pair):
    radio, wire, _ = pair
    wire.selected = "B"
    await refresh(radio)
    wire.frequencies["A"] = wire.frequencies["B"]
    await refresh(radio)
    assert await radio.get_vfo_slot() == "B"


async def test_connect_selects_a_once_and_session_reset_forgets_it(pair):
    radio, wire, poller = pair
    await poller.select_vfo_a_on_connect(read_only=False)
    await poller.select_vfo_a_on_connect(read_only=False)
    assert wire.bodies.count(b"\x07\x00") == 1
    assert value(radio, BINDING) == "A"
    wire.frequencies["B"] = wire.frequencies["A"]
    await refresh(radio)
    assert await radio.get_vfo_slot() == "A"
    poller.reset_vfo_session()
    await refresh(radio)
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.get_vfo_slot()


@pytest.mark.parametrize("selected", ["A", "B"])
async def test_frequency_write_uses_resolved_slot_never_05(pair, selected):
    radio, wire, _ = pair
    wire.selected = selected
    await refresh(radio)
    await radio.set_freq(14_245_000)
    assert wire.frequencies[selected] == 14_245_000
    other = "A" if selected == "B" else "B"
    assert wire.frequencies[other] == (7_278_000 if other == "A" else 14_244_000)
    assert not any(body[0] == 0x05 for body in wire.bodies)
    selector = b"\x00" if selected == "A" else b"\x01"
    assert b"\x25" + selector + bcd_encode(14_245_000) in wire.bodies


@pytest.mark.parametrize("slot", ["A", "B"])
async def test_unselected_frequency_write_resolves_fresh_absolute_slot(
    write_pair, slot
):
    radio, wire, _ = write_pair
    wire.selected = slot
    other = "B" if slot == "A" else "A"
    untouched = wire.frequencies[slot]
    assert (
        await radio.write_relative_vfo_frequency(7_100_000, selected=False) == 7_100_000
    )
    assert wire.frequencies == {slot: untouched, other: 7_100_000}
    assert wire.selected == slot


async def test_queued_write_refuses_selection_aba(pair, monkeypatch):
    radio, wire, _ = pair
    await radio.set_vfo_slot("A")

    async def queued_send(*args, **kwargs):
        await radio.set_vfo_slot("B")
        await radio.set_vfo_slot("A")
        await kwargs["dispatch"]()
        raise AssertionError("stale SET reached the wire")

    monkeypatch.setattr(radio, "_commander", SimpleNamespace(send=queued_send))

    # The synthetic queue runs the selection changes directly.
    async def select(slot):
        with radio._vfo_selection_change():
            wire.selected = slot

    monkeypatch.setattr(radio, "set_vfo_slot", select)
    with pytest.raises(CommandError, match="selection changed"):
        await radio.write_relative_vfo_frequency(14_245_000, selected=True)
    assert all(body[0] == 0x07 for body in wire.bodies)


async def test_partial_refresh_does_not_reuse_previous_slot_pair(pair):
    radio, wire, _ = pair
    await refresh(radio)
    wire.frequencies["A"] = 7_279_000
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)
    assert value(radio, ACTIVE) == 7_278_000
    with pytest.raises(KeyError):
        value(radio, BINDING)
    await radio.send_civ(0x03, wait_response=True)
    assert value(radio, ACTIVE) == 7_279_000
    with pytest.raises(KeyError):
        value(radio, BINDING)
    await radio.send_civ(0x25, data=b"\x01", wait_response=True)
    assert value(radio, BINDING) == "A"


async def test_profile_queries_change_frequency_only(pair):
    radio, _, _ = pair
    assert radio.profile.operating_frequency_from_03 is True
    resolve = acquisition_query_resolver_for_profile(radio.profile)
    assert resolve(ACTIVE).command == 0x03
    for slot, selector in (("A", 0), ("B", 1)):
        query = resolve(FieldPath.vfo_slot("0", slot, "freq_mode", "freq_hz"))
        assert (query.command, query.data) == (0x25, bytes([selector]))
    query = resolve(FieldPath.active("0", "freq_mode", "mode"))
    assert (query.command, query.data) == (0x26, b"\x00")
    assert resolve(OTHER) is None


async def test_mode_writes_keep_origin_main_26_route(pair):
    radio, wire, _ = pair
    await radio.set_mode(Mode.CW)
    assert any(body[:2] == b"\x26\x00" and len(body) == 5 for body in wire.bodies)
    assert not any(body[0] == 0x04 for body in wire.bodies)


@pytest.mark.parametrize("pair", ["IC-7300", "IC-705"], indirect=True)
async def test_selected_unselected_profiles_unchanged(pair):
    radio, wire, poller = pair
    assert not radio.profile.operating_frequency_from_03
    assert radio.profile.vfo_readback == "selected_unselected"
    await poller._execute(SelectVfo("B"))
    assert value(radio, ACTIVE) == 14_244_000
    assert b"\x26\x00" in wire.bodies
    assert b"\x26\x01" in wire.bodies
    query = acquisition_query_resolver_for_profile(radio.profile)(ACTIVE)
    assert (query.command, query.data) == (0x25, b"\x00")


def test_cat_and_dual_rx_profiles_do_not_opt_in():
    for model in ("FT-991A", "IC-7610"):
        assert not get_radio_profile(model).operating_frequency_from_03


@pytest.mark.parametrize("raw", ['"yes"', "1"])
def test_profile_rejects_untyped_operating_frequency_fact(tmp_path, raw):
    source = (
        Path("rigs/g7250.toml")
        .read_text()
        .replace(
            "operating_frequency_from_03 = true", f"operating_frequency_from_03 = {raw}"
        )
    )
    path = tmp_path / "bad.toml"
    path.write_text(source)
    with pytest.raises(RigLoadError, match="must be a bool"):
        load_rig(path)


async def test_shared_mechanism_uses_profile_fact_without_model_identity(pair):
    radio, wire, _ = pair
    radio._profile = replace(
        get_radio_profile("IC-705"),
        vfo_readback="selected_unselected",
        operating_frequency_from_03=True,
    )
    wire.selected = "B"
    await refresh(radio)
    assert value(radio, ACTIVE) == 14_244_000
    assert await radio.get_vfo_slot() == "B"
    await radio.set_freq(14_245_000)
    assert wire.frequencies["B"] == 14_245_000


async def test_tuning_between_reads_is_resolved_again_for_write(pair):
    radio, wire, _ = pair
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)
    await radio.send_civ(0x25, data=b"\x01", wait_response=True)
    wire.frequencies["A"] = 7_279_000
    await radio.send_civ(0x03, wait_response=True)
    assert value(radio, ACTIVE) == 7_279_000
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.get_vfo_slot()
    await radio.set_freq(7_280_000)
    await refresh(radio)
    assert await radio.get_vfo_slot() == "A"


async def test_retired_generation_cannot_restore_selection(pair):
    radio, _, _ = pair
    await refresh(radio)
    generation = radio.state_store.provider_generation
    radio.state_store.begin_provider_generation()
    for _, hex_frame in CAPTURE:
        if hex_frame[4:8] != "e0a0":
            continue
        radio._civ_runtime._apply_state_store_observations(
            parse_civ_frame(bytes.fromhex(hex_frame)), generation=generation
        )
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.get_vfo_slot()


async def test_expired_partial_pair_cannot_resolve_selection(pair, monkeypatch):
    from rigplane.runtime import _civ_rx
    from rigplane.testing.timing import VirtualClock

    clock = VirtualClock(start=100)
    clock.scope_to(monkeypatch, _civ_rx)
    radio, _, _ = pair
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=clock)
    )
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)
    a = radio.state_store.field(FieldPath.vfo_slot("0", "A", "freq_mode", "freq_hz"))
    clock.advance(a.max_age + 1)
    await radio.send_civ(0x25, data=b"\x01", wait_response=True)
    await radio.send_civ(0x03, wait_response=True)
    assert value(radio, ACTIVE) == 7_278_000
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.get_vfo_slot()
    await radio.set_freq(7_279_000)
    await refresh(radio)
    assert await radio.get_vfo_slot() == "A"


async def test_expired_resolved_binding_is_refreshed_inside_write(pair, monkeypatch):
    from rigplane.runtime import _civ_rx
    from rigplane.testing.timing import VirtualClock

    clock = VirtualClock(start=100)
    clock.scope_to(monkeypatch, _civ_rx)
    radio, wire, _ = pair
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=clock)
    )
    await refresh(radio)
    binding = radio.state_store.field(BINDING)
    clock.advance(binding.max_age + 1)
    start = len(wire.bodies)
    await radio.set_freq(7_279_000)
    assert wire.bodies[start : start + 3] == [b"\x03", b"\x25\x00", b"\x25\x01"]
    assert wire.frequencies["A"] == 7_279_000


async def test_03_before_old_selected_slot_cannot_change_legacy_current(pair):
    radio, wire, _ = pair
    wire.selected = "B"
    await refresh(radio)
    assert radio.radio_state.main.freq == 14_244_000
    wire.selected = "A"
    await radio.send_civ(0x03, wait_response=True)
    assert radio.radio_state.main.freq == 7_278_000
    await radio.send_civ(0x25, data=b"\x01", wait_response=True)
    assert radio.radio_state.main.freq == 7_278_000
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)
    assert radio.radio_state.main.freq == 7_278_000
    await radio.send_civ(0x03, wait_response=True)
    assert await radio.get_vfo_slot() == "A"
    assert radio.radio_state.main.vfo_a.freq_hz == 7_278_000
    assert radio.radio_state.main.vfo_b.freq_hz == 14_244_000


@pytest.mark.parametrize("pair", ["G7250", "IC-705"], indirect=True)
@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("outcome", ["success", "nak", "unacknowledged", "unavailable"])
async def test_frequency_write_lifecycle_is_shared(
    pair, monkeypatch, selected, outcome
):
    radio, wire, _ = pair
    wire.selected = "B"
    events = []
    wrote = False

    async def intercept(command, data, execute):
        nonlocal wrote
        if command == 0x25 and len(data) == 6:
            wrote = True
            events.append("set")
            if outcome in {"nak", "unacknowledged"}:
                return (
                    parse_civ_frame(build_civ_frame(0xE0, radio._radio_addr, 0xFA))
                    if outcome == "nak"
                    else None
                )
        elif command == 0x25 and wrote:
            events.append("read")
            if outcome == "unavailable":
                return None
        return await execute()

    if radio.profile.operating_frequency_from_03:
        execute = radio._civ_runtime._execute_civ_raw

        async def raw(frame, **kwargs):
            request = parse_civ_frame(frame)
            return await intercept(
                request.command, request.data, lambda: execute(frame, **kwargs)
            )

        monkeypatch.setattr(radio._civ_runtime, "_execute_civ_raw", raw)
    else:
        send = radio.send_civ

        async def relative(command, sub=None, *, data=b"", **kwargs):
            return await intercept(
                command, data, lambda: send(command, sub, data=data, **kwargs)
            )

        monkeypatch.setattr(radio, "send_civ", relative)

    async def write():
        return await radio.write_relative_vfo_frequency(
            7_100_000,
            selected=selected,
            before_set=lambda: events.append("before"),
            after_ack=lambda: events.append("ack"),
            after_readback=lambda: events.append("readback"),
        )

    if outcome == "success":
        assert await write() == 7_100_000
        assert wire.frequencies["B" if selected else "A"] == 7_100_000
    else:
        with pytest.raises(CommandError):
            await write()
    phases = [event for event in events if event != "before"]
    assert phases == (
        ["set"]
        if outcome in {"nak", "unacknowledged"}
        else ["set", "ack", "read", "readback"]
    )
    assert events[0] == "before"
    if "ack" in events:
        assert "before" not in events[events.index("ack") :]


async def test_normalized_public_contract_does_not_claim_unselected_mode(pair):
    radio, _, _ = pair
    assert radio.profile.vfo_readback == "selected_unselected"
    resolve = acquisition_query_resolver_for_profile(radio.profile)
    assert resolve(FieldPath.unselected("0", "freq_mode", "mode")) is None
    for selector in (0, 1):
        await radio.send_civ(0x26, data=bytes([selector]), wait_response=True)
    assert value(radio, FieldPath.active("0", "freq_mode", "mode")) == "LSB"
    with pytest.raises(KeyError):
        value(radio, FieldPath.unselected("0", "freq_mode", "mode"))
    assert get_radio_profile("FT-991A").vfo_readback == "absolute"


async def test_select_vfo_refreshes_current_mode_before_decoding_width(monkeypatch):
    from test_g7250_local_api import _station
    from test_web_controller import request
    from rigplane.testing.timing import await_until

    async with _station(monkeypatch, bind=False) as station:
        web, radio, fake, _, executed, poller = station
        capabilities = await request(web, "GET", "/api/v1/capabilities")
        assert capabilities.status == 200
        assert capabilities.payload["vfoReadback"] == "selected_unselected"
        fake.vfo_settings[1] = (0x02, 2, 0x29)  # AM FIL2, 6000 Hz
        for command, sub, data in (
            (0x03, None, b""),
            (0x26, None, b"\x00"),
            (0x1A, 0x03, b""),
        ):
            await radio.send_civ(command, sub, data=data, wait_response=True)
        assert web.build_public_state()["main"]["filterWidth"] == 1700
        for slot, expected in (
            ("B", (7_050_000, "AM", 2, 6000)),
            ("A", (7_138_000, "LSB", 1, 1700)),
        ):
            executed.clear()
            response = await request(
                web,
                "POST",
                "/api/v1/commands",
                {"id": f"select-{slot}", "name": "select_vfo", "params": {"vfo": slot}},
            )
            assert response.status == 200, response.payload
            assert response.payload["ok"] is True
            await asyncio.wait_for(executed.wait(), 5)
            state = web.build_public_state()
            assert state["main"]["freqHz"] == expected[0]
            for name in ("mode", "filter", "filterWidth"):
                assert state["fieldStatus"][f"main.{name}"]["observed"] is False
            await poller._send_query()
            await await_until(
                lambda: web.build_public_state()["main"]["filterWidth"] == expected[3],
                timeout=5,
            )
            current = web.build_public_state()["main"]
            assert (
                current["freqHz"],
                current["mode"],
                current["filter"],
                current["filterWidth"],
            ) == expected
            assert current["activeSlot"] == slot
            selected = current["vfoA" if slot == "A" else "vfoB"]
            assert (
                selected["freqHz"],
                selected["mode"],
                selected["filterNum"],
            ) == expected[:3]


async def test_g7250_absolute_frequency_reads_survive_vfo_selection() -> None:
    fake = CivSerialFake(
        model="G7250", model_id=b"\xa0", frequency_hz=7_278_000, echo=False
    )
    reader, writer = await fake.open_serial_connection()

    async def request(command: int, data: bytes = b"") -> bytes:
        writer.write(
            build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, command, data=data)
        )
        return await reader.readuntil(b"\xfd")

    # Both slots initially use the constructor frequency, then B is tuned apart.
    assert await request(0x25, b"\x01") == bytes.fromhex("fefee0a025010080270700fd")
    assert (
        parse_civ_frame(await request(0x25, bytes.fromhex("010040241400"))).command
        == 0xFB
    )
    for selected in (0, 1, 0):
        assert parse_civ_frame(await request(0x07, bytes([selected]))).command == 0xFB
        assert await request(0x25, b"\x00") == bytes.fromhex("fefee0a025000080270700fd")
        assert await request(0x25, b"\x01") == bytes.fromhex("fefee0a025010040241400fd")
        operating = "fefee0a0030040241400fd" if selected else "fefee0a0030080270700fd"
        assert await request(0x03) == bytes.fromhex(operating)

    fake.frequency_hz = 7_135_000
    assert await request(0x25, b"\x00") == bytes.fromhex("fefee0a025000050130700fd")
    assert (
        parse_civ_frame(await request(0x05, bytes.fromhex("0040071400"))).command
        == 0xFB
    )
    assert await request(0x25, b"\x00") == bytes.fromhex("fefee0a025000040071400fd")


@pytest.mark.parametrize("data", [b"", b"\x02", b"\x01\x00", b"\x00" * 7])
async def test_g7250_refuses_invalid_frequency_selector_shapes(data: bytes) -> None:
    fake = CivSerialFake(model="G7250", model_id=b"\xa0", echo=False)
    reader, writer = await fake.open_serial_connection()
    writer.write(build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x25, data=data))
    reply = await reader.readuntil(b"\xfd")
    assert parse_civ_frame(reply).command == 0xFA


async def test_first_frequency_reply_preserves_already_observed_current_mode(pair):
    radio, _, _ = pair
    await radio.send_civ(0x26, data=b"\x00", wait_response=True)
    path = FieldPath.active("0", "freq_mode", "mode")
    before = radio.state_store.field(path)
    await refresh(radio)
    after = radio.state_store.field(path)
    assert after.value == before.value == "LSB"
    assert after.last_observed_monotonic == before.last_observed_monotonic


def test_normalized_frequency_support_does_not_advertise_relative_mode_write():
    radio = IcomRadio("127.0.0.1", model="G7250")
    assert radio.supports_command("write_relative_vfo_frequency")
    assert not radio.supports_command("write_relative_vfo_mode")


async def test_selection_reset_during_03_does_not_schedule_retired_refresh(
    pair, monkeypatch
):
    radio, _, poller = pair
    get_freq = radio.get_freq
    refreshed = []

    async def reset_during_read(*args, **kwargs):
        result = await get_freq(*args, **kwargs)
        poller.reset_vfo_session()
        return result

    monkeypatch.setattr(radio, "get_freq", reset_during_read)
    monkeypatch.setattr(
        poller,
        "_request_post_write_readback",
        lambda *args, **kwargs: refreshed.append(args),
    )
    await poller._execute(SelectVfo("B"))
    assert refreshed == []
    with pytest.raises(KeyError):
        value(radio, BINDING)

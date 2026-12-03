"""MOR-5291: one CI-V A/B path with profile-declared selector meanings."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from rigplane.commands import build_civ_frame, parse_civ_frame
from rigplane.core.exceptions import CommandError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, FreshnessState, StateStore
from rigplane.core.tx_target import KnownTxTarget, UnknownTxTarget
from rigplane.core.types import bcd_decode, bcd_encode
from rigplane.core.types import Mode
from rigplane.runtime._state_queries import acquisition_query_resolver_for_profile
from rigplane.runtime.radio import IcomRadio
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SelectVfo

from serial_stub import SplitIcomTransport

# Trimmed from the receive-only G7250 LAN capture, 2026-12-03,
# t=29.125347..29.202824; scope frames omitted. Keep the A reply AFTER B select.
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
        request = parse_civ_frame(packet[packet.index(b"\xfe\xfe") :])
        command, data = request.command, request.data
        self.bodies.append(bytes([command]) + data)
        absolute = self.radio.profile.vfo_readback == "absolute"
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
        elif command == 0x26:
            reply = bytes([command]) + data + b"\x00\x00\x01"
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
    model = getattr(request, "param", "G7250")
    radio = IcomRadio("127.0.0.1", model=model)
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


def value(radio, path):
    return radio.state_store.snapshot().field(path).value


async def test_exact_capture_b_select_does_not_publish_a_as_current(pair):
    radio, wire, poller = pair
    assert radio.profile.vfo_readback == "absolute"
    await radio.set_vfo_slot("B")  # Real tracker consumes 07 01 echo as ACK.
    assert wire.bodies == [b"\x07\x01"]
    assert value(radio, FieldPath.active_slot("0")) == "B"
    for direction, hex_frame in CAPTURE[2:]:
        if direction != "r2c":
            continue
        await radio._civ_runtime._route_civ_frame(
            parse_civ_frame(bytes.fromhex(hex_frame)), generation=radio._civ_epoch
        )
        try:
            current = value(radio, FieldPath.active("0", "freq_mode", "freq_hz"))
        except KeyError:
            continue
        assert current == 14_244_000
    assert (
        value(radio, FieldPath.vfo_slot("0", "A", "freq_mode", "freq_hz")) == 7_278_000
    )
    assert (
        value(radio, FieldPath.vfo_slot("0", "B", "freq_mode", "freq_hz")) == 14_244_000
    )
    assert value(radio, FieldPath.active("0", "freq_mode", "freq_hz")) == 14_244_000
    assert value(radio, FieldPath.unselected("0", "freq_mode", "freq_hz")) == 7_278_000
    await radio.send_civ(0x0F, wait_response=True)
    assert poller._compute_tx_target() == KnownTxTarget(
        receiver="MAIN", slot="B", frequency_hz=14_244_000
    )
    wire.split = True
    await radio.send_civ(0x0F, wait_response=True)
    assert poller._compute_tx_target() == KnownTxTarget(
        receiver="MAIN", slot="A", frequency_hz=7_278_000
    )


@pytest.mark.parametrize("pair", ["G7250", "IC-7300", "IC-705"], indirect=True)
async def test_shared_select_binding_and_tx_target(pair):
    radio, wire, poller = pair
    await poller._execute(SelectVfo("B"))
    assert value(radio, FieldPath.active_slot("0")) == "B"
    assert value(radio, FieldPath.active("0", "freq_mode", "freq_hz")) == 14_244_000
    assert (
        value(radio, FieldPath.vfo_slot("0", "A", "freq_mode", "freq_hz")) == 7_278_000
    )
    assert (
        value(radio, FieldPath.vfo_slot("0", "B", "freq_mode", "freq_hz")) == 14_244_000
    )
    if radio.profile.vfo_readback == "absolute":
        assert not any(body[0] == 0x26 for body in wire.bodies)
        with pytest.raises(KeyError):
            value(radio, FieldPath.vfo_slot("0", "A", "freq_mode", "mode"))
        for builder in (FieldPath.active, FieldPath.unselected):
            with pytest.raises(KeyError):
                value(radio, builder("0", "freq_mode", "data_mode"))
    else:
        assert b"\x26\x00" in wire.bodies and b"\x26\x01" in wire.bodies


async def test_unknown_selection_preserves_absolute_slots_without_guessing(pair):
    radio, _, poller = pair
    for direction, hex_frame in CAPTURE[2:]:
        if direction == "r2c":
            await radio._civ_runtime._route_civ_frame(
                parse_civ_frame(bytes.fromhex(hex_frame)), generation=radio._civ_epoch
            )
    assert (
        value(radio, FieldPath.vfo_slot("0", "B", "freq_mode", "freq_hz")) == 14_244_000
    )
    for path in (
        FieldPath.active_slot("0"),
        FieldPath.active("0", "freq_mode", "freq_hz"),
        FieldPath.active("0", "freq_mode", "mode"),
    ):
        with pytest.raises(KeyError):
            value(radio, path)
    assert isinstance(poller._compute_tx_target(), UnknownTxTarget)
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.read_relative_vfo(selected=True)


async def test_connect_policy_selects_a_once_and_reset_loses_selection(pair):
    radio, wire, poller = pair
    await poller.select_vfo_a_on_connect(read_only=False)
    await poller.select_vfo_a_on_connect(read_only=False)
    assert wire.bodies.count(b"\x07\x00") == 1
    assert value(radio, FieldPath.active_slot("0")) == "A"
    poller.reset_vfo_session()
    with pytest.raises(KeyError):
        value(radio, FieldPath.active_slot("0"))


async def test_absolute_poll_queries_read_slots_and_plain_selected_mode(pair):
    radio, _, _ = pair
    resolver = acquisition_query_resolver_for_profile(radio.profile)
    for slot, selector in (("A", 0), ("B", 1)):
        query = resolver(FieldPath.vfo_slot("0", slot, "freq_mode", "freq_hz"))
        assert (
            query is not None
            and query.command == 0x25
            and query.data == bytes([selector])
        )
    query = resolver(FieldPath.active("0", "freq_mode", "mode"))
    assert query is not None and query.command == 0x04
    assert resolver(FieldPath.unselected("0", "freq_mode", "mode")) is None
    assert not replace(radio.profile, protocol_type="yaesu_cat").has_civ_ab_readback
    assert not replace(radio.profile, receiver_count=2).has_civ_ab_readback


def test_absolute_frequency_refresh_does_not_renew_mode():
    clock = FreshnessClock(start=10)
    store = StateStore(freshness_clock=clock)
    store.configure_relative_vfo_retention(
        generation=store.provider_generation,
        max_age=8,
        coherence_window=2,
        require_mode=False,
    )

    def observe(path, value):
        store.apply_current(
            Observation(
                path=path,
                value=value,
                source=SourceMetadata(source="command_response", provider="icom_civ"),
                timestamp_monotonic=clock.now(),
            )
        )

    observe(FieldPath.active_slot("0"), "B")
    mode = FieldPath.active("0", "freq_mode", "mode")
    observe(mode, "LSB")
    for _ in range(4):
        observe(FieldPath.active("0", "freq_mode", "freq_hz"), 14_244_000)
        observe(FieldPath.unselected("0", "freq_mode", "freq_hz"), 7_278_000)
        clock.advance(3)
    store.mark_stale_due(now=clock.now())
    assert store.field(mode).freshness is FreshnessState.STALE
    assert (
        store.field(FieldPath.vfo_slot("0", "B", "freq_mode", "mode")).freshness
        is FreshnessState.STALE
    )
    assert (
        store.field(FieldPath.active("0", "freq_mode", "freq_hz")).freshness
        is FreshnessState.FRESH
    )


@pytest.mark.parametrize("reject", [False, True])
async def test_bare_sdk_selection_invalidates_current_without_poller(
    monkeypatch, reject
):
    radio = IcomRadio("127.0.0.1", model="G7250")
    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    response = AsyncMock(return_value=parse_civ_frame(bytes.fromhex("fefee0a0fbfd")))
    monkeypatch.setattr(radio, "_send_civ_expect", response)
    await radio.set_vfo_slot("A")
    radio._civ_runtime._update_state_cache_from_frame(
        parse_civ_frame(bytes.fromhex("fefee0a0030080270700fd"))
    )
    assert value(radio, FieldPath.active("0", "freq_mode", "freq_hz")) == 7_278_000
    if reject:
        response.return_value = parse_civ_frame(bytes.fromhex("fefee0a0fafd"))
        with pytest.raises(CommandError):
            await radio.set_vfo_slot("B")
        with pytest.raises(CommandError, match="selection is unknown"):
            await radio.get_vfo_slot()
    else:
        await radio.set_vfo_slot("B")
        assert await radio.get_vfo_slot() == "B"
    with pytest.raises(KeyError):
        value(radio, FieldPath.active("0", "freq_mode", "freq_hz"))


async def test_ambiguous_mode_writes_fail_before_io(pair):
    radio, wire, _ = pair
    with pytest.raises(CommandError, match="unverified"):
        await radio.set_mode(Mode.USB)
    with pytest.raises(CommandError, match="unavailable"):
        await radio.write_relative_vfo_mode(Mode.USB, selected=False)
    assert wire.bodies == []


async def test_queued_absolute_frequency_write_refuses_after_selection_aba(
    pair, monkeypatch
):
    radio, wire, _ = pair
    await radio.set_vfo_slot("A")

    async def queued_send(*args, **kwargs):
        await radio.set_vfo_slot("B")
        await radio.set_vfo_slot("A")
        kwargs["is_current"]()
        raise AssertionError("stale SET must not reach the wire")

    monkeypatch.setattr(radio, "send_civ", queued_send)
    with pytest.raises(CommandError, match="selection changed"):
        await radio.write_relative_vfo_frequency(14_245_000, selected=False)
    assert all(body[0] == 0x07 for body in wire.bodies)


async def test_absolute_tuple_rejects_selection_aba_during_mode_read(pair, monkeypatch):
    radio, _, _ = pair
    await radio.set_vfo_slot("A")
    original = radio._send_civ_expect

    async def read(frame, **kwargs):
        response = await original(frame, **kwargs)
        if frame[4] == 0x04:
            await radio.set_vfo_slot("B")
            await radio.set_vfo_slot("A")
        return response

    monkeypatch.setattr(radio, "_send_civ_expect", read)
    with pytest.raises(CommandError, match="selection changed"):
        await radio.read_relative_vfo(selected=True)


@pytest.mark.parametrize("selected", ["A", "B"])
async def test_normal_frequency_set_uses_selected_absolute_slot(pair, selected):
    radio, wire, _ = pair
    await radio.set_vfo_slot(selected)
    await radio.set_freq(14_245_000)
    assert wire.frequencies[selected] == 14_245_000
    other = "B" if selected == "A" else "A"
    assert wire.frequencies[other] == (14_244_000 if other == "B" else 7_278_000)
    selector = b"\x01" if selected == "B" else b"\x00"
    assert wire.bodies[-2:] == [
        b"\x25" + selector + bcd_encode(14_245_000),
        b"\x25" + selector,
    ]


@pytest.mark.parametrize("split", [False, True])
async def test_current_frequency_read_uses_selected_b_even_with_split(pair, split):
    radio, wire, _ = pair
    await radio.set_vfo_slot("B")
    wire.split = split
    assert await radio.get_freq(bypass_cache=True) == 14_244_000
    assert wire.bodies[-1] == b"\x25\x01"

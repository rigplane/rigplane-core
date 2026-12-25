"""Store writes the channel record itself where fresh reads supply it (MOR-6402).

``08 <channel>`` + ``09`` cannot Store while the radio is in memory mode: the
select switches to the target channel, so ``09`` has that channel's own content
to write (measured on IC-705 and IC-7300, 2026-12-23). A profile whose whole
record can be read from the operating state writes ``1A 00`` by number instead.

The peer here is an in-process simulation of that measured behaviour; no radio
is involved.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from _helpers import CIV_HEADER_SIZE, wrap_civ_in_udp
from rigplane.commands import CONTROLLER_ADDR
from rigplane.commands._frame import build_civ_frame
from rigplane.commands._memory_layout import (
    record_built_from_reads,
    record_field_offset,
)
from rigplane.core.exceptions import (
    CommandRejectedError,
    ConnectionError,
    MemoryStoreRejectedError,
)
from rigplane.commands._codec import bcd_encode_value
from rigplane.core.types import bcd_encode
from rigplane.profiles import get_radio_profile
from rigplane.testing.timing import VirtualClock
from test_memory_write_gate import _drive_store
from test_memory_write_layouts import (
    _MemoryStoreTransport,
    _build,
    _mem,
    _scope_clock,
    _sim_radio,
)

_RECORD_STORE = ("IC-7300", "IC-7300MK2")
_ADDR = {"IC-7300": 0x94, "IC-7300MK2": 0xB6}
_FREQ_HZ = 14_074_000


class _StoreRadio(_MemoryStoreTransport):
    """Operating state + memory bank + the VFO/memory mode Store depends on."""

    def __init__(self, model: str) -> None:
        super().__init__(get_radio_profile(model).memory, _ADDR[model])
        self.memory_mode = False
        self.selected = b"\x00\x01"
        self.refuse_record = False
        self.silent: bytes | None = None
        self.refused_read: bytes | None = None
        self.on_split_read: Callable[[], object] | None = None
        self.state: dict[bytes, bytes] = {
            b"\x03": bcd_encode(_FREQ_HZ),
            b"\x04": b"\x01\x02",  # USB, FIL2
            b"\x0f": b"\x00",  # split off
            b"\x1a\x06": b"\x01\x02",  # DATA on
            b"\x16\x42": b"\x00",
            b"\x16\x43": b"\x01",  # TSQL
            b"\x1b\x00": b"\x00\x08\x85",
            b"\x1b\x01": b"\x00\x10\x00",
        }

    @property
    def sent(self) -> list[bytes]:
        return [packet[CIV_HEADER_SIZE:][4:-1] for packet in self.sent_packets]

    def _reply(self, command: int, sub: int | None = None, data: bytes = b"") -> None:
        self.queue_response(
            wrap_civ_in_udp(
                build_civ_frame(
                    CONTROLLER_ADDR, self._radio_addr, command, sub=sub, data=data
                )
            )
        )

    async def send_tracked(self, data: bytes) -> None:
        body = data[CIV_HEADER_SIZE:][4:-1]
        if self.silent is not None and body.startswith(self.silent):
            self.sent_packets.append(data)
            return
        if body == self.refused_read:
            self.sent_packets.append(data)
            self._reply(0xFA)
            return
        if body[:2] == b"\x1a\x00":
            if self.refuse_record and len(body) > 5:
                self.sent_packets.append(data)
                self._reply(0xFA)
                return
            await super().send_tracked(data)
            return
        self.sent_packets.append(data)
        if body == b"\x0f" and self.on_split_read is not None:
            self.on_split_read()
        if body in self.state:
            self._reply(body[0], body[1] if len(body) > 1 else None, self.state[body])
        elif body == b"\x08":
            self.memory_mode = True
            self._reply(0xFB)
        elif body[0] == 0x08:
            self.selected = body[1:]
            self._reply(0xFB)
        elif body == b"\x09":
            # In memory mode the radio is ON the selected channel now, so an
            # empty one leaves it nothing to write.
            refused = self.memory_mode and self.selected not in self._slots
            self._reply(0xFA if refused else 0xFB)
        else:  # pragma: no cover - names the frame a change started to send
            raise AssertionError(f"unexpected frame {body.hex()}")


def _field(model: str, record: bytes, name: str) -> bytes:
    layout = get_radio_profile(model).memory.write_layout
    field = next(f for f in layout.fields if f.field == name)
    start = record_field_offset(layout, field)
    return record[start : start + field.length]


def _seed(model: str, peer: _StoreRadio, channel: int, *, mark: int) -> bytes:
    """A stored channel with a name and a select-memory mark."""
    frame = _build(model, _mem(model, channel=channel, name="OLD NAME"))
    record = bytearray(frame[8:-1])
    record[0] = mark
    peer._slots[bcd_encode_value(channel, byte_count=2)] = bytes(record)
    return bytes(record)


async def _run(radio: Any, clock: VirtualClock, coro: Any) -> Any:
    return await _drive_store(asyncio.create_task(coro), clock, "the memory command")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock):
    radios = []

    def make(model: str):
        _scope_clock(monkeypatch, virtual_clock)
        peer = _StoreRadio(model)
        radio = _sim_radio(model, peer, virtual_clock)
        radios.append(radio)
        return radio, peer

    yield make
    for radio in radios:
        radio._connected = False


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("IC-7300", True),
        ("IC-7300MK2", True),
        ("IC-7610", False),  # no declared tone reads
        ("IC-705", False),  # duplex, offset, DTCS and call signs
        ("IC-9700", False),
    ],
)
def test_the_profile_decides_who_writes_the_record(model: str, expected: bool) -> None:
    profile = get_radio_profile(model)
    assert record_built_from_reads(profile.memory, profile.command_map.has) is expected


def test_a_profile_missing_one_read_keeps_select_and_write() -> None:
    profile = get_radio_profile("IC-7300")
    assert not record_built_from_reads(
        profile.memory,
        lambda name: name != "get_tsql_freq" and profile.command_map.has(name),
    )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", _RECORD_STORE)
async def test_store_into_an_empty_channel_from_memory_mode(
    store, virtual_clock: VirtualClock, model: str
) -> None:
    radio, peer = store(model)
    _seed(model, peer, 98, mark=0)
    await _run(radio, virtual_clock, radio.set_memory_mode(98, group=0))
    before = len(peer.sent)

    await _run(radio, virtual_clock, radio.memory_write(99))

    frames = peer.sent[before:]
    assert not [frame for frame in frames if frame[0] in (0x07, 0x08, 0x09)]
    assert peer.memory_mode and peer.selected == b"\x00\x98"  # nothing moved
    record = peer._slots[b"\x00\x99"]
    assert _field(model, record, "select") == b"\x00"
    assert _field(model, record, "frequency") == bcd_encode(_FREQ_HZ)
    assert _field(model, record, "mode") == b"\x01"
    assert _field(model, record, "filter") == b"\x02"
    assert _field(model, record, "data_tone") == b"\x12"  # DATA on, TSQL
    assert _field(model, record, "tone") == b"\x00\x08\x85"
    assert _field(model, record, "tsql") == b"\x00\x10\x00"
    assert _field(model, record, "name").strip() == b""
    assert record[1:15] == record[15:29]  # the TX copy equals the RX block

    [entry] = await _run(radio, virtual_clock, radio.read_memory_entries(0, [99]))
    assert (entry.frequency_hz, entry.mode, entry.data_mode) == (_FREQ_HZ, "USB", True)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", _RECORD_STORE)
async def test_store_over_a_channel_keeps_its_name_and_mark(
    store, virtual_clock: VirtualClock, model: str
) -> None:
    radio, peer = store(model)
    old = _seed(model, peer, 7, mark=0x13)  # split on, select mark 3

    await _run(radio, virtual_clock, radio.memory_write(7))

    record = peer._slots[b"\x00\x07"]
    assert peer.sent[0] == b"\x1a\x00\x00\x07"  # the slot is read first
    assert _field(model, record, "name") == _field(model, old, "name")
    assert _field(model, record, "select") == b"\x03"  # mark kept, split is off now
    assert _field(model, record, "frequency") == bcd_encode(_FREQ_HZ)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", _RECORD_STORE)
@pytest.mark.parametrize(
    "case", ["split on", "tone and tsql", "unknown mode", "unreadable slot"]
)
async def test_what_the_record_cannot_carry_is_left_to_the_radio(
    store, virtual_clock: VirtualClock, model: str, case: str
) -> None:
    radio, peer = store(model)
    if case == "split on":
        peer.state[b"\x0f"] = b"\x01"
    elif case == "tone and tsql":
        peer.state[b"\x16\x42"] = b"\x01"
    elif case == "unknown mode":
        peer.state[b"\x04"] = b"\x99\x01"
    else:
        record = bytearray(_seed(model, peer, 7, mark=0))
        record[1] = 0xFF  # not BCD
        peer._slots[b"\x00\x07"] = bytes(record)

    await _run(radio, virtual_clock, radio.memory_write(7))

    assert peer.sent[-2:] == [b"\x08\x00\x07", b"\x09"]
    assert not [f for f in peer.sent if f[:2] == b"\x1a\x00" and len(f) > 4]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", _RECORD_STORE)
@pytest.mark.parametrize("case", ["split on", "tone and tsql"])
async def test_what_the_record_cannot_carry_is_refused_in_memory_mode(
    store, virtual_clock: VirtualClock, model: str, case: str
) -> None:
    radio, peer = store(model)
    old = _seed(model, peer, 7, mark=0)
    await _run(radio, virtual_clock, radio.set_memory_mode(98, group=0))
    before = len(peer.sent)
    peer.state[b"\x0f" if case == "split on" else b"\x16\x42"] = b"\x01"

    with pytest.raises(MemoryStoreRejectedError) as error:
        await _run(radio, virtual_clock, radio.memory_write(7))

    assert error.value.outcome == "restored"
    assert not [f for f in peer.sent[before:] if f[0] in (0x08, 0x09) or len(f) > 4]
    assert peer.selected == b"\x00\x98"
    assert peer._slots[b"\x00\x07"] == old


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", _RECORD_STORE)
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(b"\x1a\x00\x00\x07", id="slot"),
        pytest.param(b"\x0f", id="split"),
        pytest.param(b"\x03", id="frequency"),
        pytest.param(b"\x04", id="mode"),
        pytest.param(b"\x1a\x06", id="data mode"),
        pytest.param(b"\x16\x42", id="tone on"),
        pytest.param(b"\x16\x43", id="tsql on"),
        pytest.param(b"\x1b\x00", id="tone"),
        pytest.param(b"\x1b\x01", id="tsql"),
    ],
)
async def test_a_refused_read_leaves_the_store_to_the_radio(
    store, virtual_clock: VirtualClock, model: str, read: bytes
) -> None:
    radio, peer = store(model)
    old = _seed(model, peer, 7, mark=0)
    peer.refused_read = read

    await _run(radio, virtual_clock, radio.memory_write(7))

    assert read in peer.sent
    assert peer.sent[-2:] == [b"\x08\x00\x07", b"\x09"]
    assert not [f for f in peer.sent if f[:2] == b"\x1a\x00" and len(f) > 4]
    assert peer._slots[b"\x00\x07"] == old  # no record written, not even a partial one


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_refused_record_is_reported_and_moves_nothing(
    store, virtual_clock: VirtualClock
) -> None:
    radio, peer = store("IC-7300")
    peer.refuse_record = True
    with pytest.raises(CommandRejectedError) as error:
        await _run(radio, virtual_clock, radio.memory_write(7))
    # Not the "radio is in memory mode" refusal: that is not why it failed.
    assert not isinstance(error.value, MemoryStoreRejectedError)
    assert not [frame for frame in peer.sent if frame[0] in (0x08, 0x09)]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_an_unanswered_read_writes_nothing(
    store, virtual_clock: VirtualClock
) -> None:
    radio, peer = store("IC-7300")
    peer.silent = b"\x1b\x01"
    with pytest.raises(Exception, match="timed out|No response"):
        await _run(radio, virtual_clock, radio.memory_write(7))
    assert not [f for f in peer.sent if f[0] in (0x08, 0x09) or len(f) > 4]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("split", [b"\x00", b"\x01"], ids=["record", "select + 09"])
async def test_a_reconnect_during_the_reads_writes_nothing(
    store, virtual_clock: VirtualClock, split: bytes
) -> None:
    radio, peer = store("IC-7300")
    peer.state[b"\x0f"] = split  # split on ends in the select + 09 Store
    peer.on_split_read = radio.state_store.begin_provider_generation
    with pytest.raises(ConnectionError, match="Connection changed"):
        await _run(radio, virtual_clock, radio.memory_write(7))
    assert b"\x0f" in peer.sent
    assert not [f for f in peer.sent if f[0] in (0x08, 0x09)]
    assert not [f for f in peer.sent if f[:2] == b"\x1a\x00" and len(f) > 4]

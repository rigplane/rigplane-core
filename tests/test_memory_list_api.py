"""Read-only memory listing: radio method and ``GET /api/v1/memories`` (MOR-3627).

The radio answers from the real-shaped IC-705 golden record (MOR-3650); the
requests the server sends are checked on the wire.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest

from rigplane.backends.rigctld_client import RigctldClientRadio
from rigplane.commands import CONTROLLER_ADDR
from rigplane.commands._frame import build_civ_frame
from rigplane.commands.commander import Priority
from rigplane.core.exceptions import CommandError, TimeoutError
from rigplane.core.radio_protocol import MemoryReadCapable
from rigplane.radio import IcomRadio
from rigplane.types import CivFrame
from rigplane.web.server import WebConfig, WebServer
from _helpers import wrap_civ_in_udp
from test_icom_memory_entry import _IC705_GOLDEN, _block, _ic9700_reply
from test_mor2899_api_info_rigctld import _MemoryWriter, _status_and_json
from test_radio import MockTransport


_RADIOS: list[IcomRadio] = []


@pytest.fixture(autouse=True)
def _disconnect_radios():
    yield
    for radio in _RADIOS:
        radio._connected = False  # keeps the "collected while connected" warning quiet
    _RADIOS.clear()


def _radio(model: str = "IC-705", answers: dict[tuple[int, int], bytes] | None = None):
    """A connected radio whose CI-V reads are answered from ``answers``."""
    radio = IcomRadio("192.168.1.100", model=model)
    radio._civ_transport = MockTransport()
    radio._ctrl_transport = radio._civ_transport
    radio._connected = True
    _RADIOS.append(radio)
    sent: list[tuple[bytes, Priority]] = []
    answers = {(0, 4): _IC705_GOLDEN} if answers is None else answers

    async def fake_send(frame: bytes, *, priority: Priority, **_: Any) -> CivFrame:
        sent.append((frame, priority))
        address = frame[6:-1]
        slot = (int(address[:2].hex()), int(address[2:4].hex()))
        data = answers.get(slot, address + b"\xff")
        return CivFrame(0xE0, 0xA4, 0x1A, 0x00, data, 0x00)

    radio._send_civ_raw = fake_send  # type: ignore[method-assign]
    radio.sent = sent  # type: ignore[attr-defined]
    return radio


def _channel_radio(addr: int, model: str, answers: dict[bytes, bytes]):
    """A connected radio whose channel-addressed 1A 00 reads (the 2-byte
    BCD address, MOR-6205) are answered from ``answers``; anything else
    reads back empty."""
    radio = IcomRadio("192.168.1.100", model=model)
    radio._civ_transport = radio._ctrl_transport = MockTransport()
    radio._connected = True
    _RADIOS.append(radio)
    sent: list[tuple[bytes, Priority]] = []

    async def fake_send(frame: bytes, *, priority: Priority, **_: Any) -> CivFrame:
        sent.append((frame, priority))
        address = frame[6:-1]
        return CivFrame(
            0xE0, addr, 0x1A, 0x00, answers.get(address, address + b"\xff"), 0x00
        )

    radio._send_civ_raw = fake_send  # type: ignore[method-assign]
    radio.sent = sent  # type: ignore[attr-defined]
    return radio


@pytest.mark.asyncio
async def test_read_memory_entries_returns_slots_in_order_at_background_priority() -> (
    None
):
    radio = _radio()
    assert isinstance(radio, MemoryReadCapable)
    entries = await radio.read_memory_entries(0, [3, 4, 5])
    assert [(e.channel, e.empty) for e in entries] == [(3, True), (4, False), (5, True)]
    assert entries[1].name == "TEST RPT"
    assert [frame for frame, _ in radio.sent] == [
        bytes.fromhex(f"fefea4e01a000000{channel:04d}fd") for channel in (3, 4, 5)
    ]
    assert {priority for _, priority in radio.sent} == {Priority.BACKGROUND}


@pytest.mark.asyncio
async def test_a_reply_for_another_slot_is_an_error() -> None:
    other = _radio(answers={(0, 4): _IC705_GOLDEN[:3] + b"\x05" + _IC705_GOLDEN[4:]})
    with pytest.raises(CommandError, match="answered memory slot 0/5"):
        await other.read_memory_entries(0, [4])


@pytest.mark.asyncio
async def test_a_profile_without_memory_channels_refuses() -> None:
    with pytest.raises(CommandError, match="declares no memory channels"):
        await _radio("X6100").read_memory_entries(0, [0])


@pytest.mark.asyncio
async def test_a_channel_list_profile_has_no_verified_read_layout() -> None:
    """FTX-1 declares a channel-addressed [memory] section with no write
    record (no decode data), so the single-channel read refuses like the
    listing does."""
    with pytest.raises(CommandError, match="no verified CI-V memory read layout"):
        await _radio("FTX-1").read_memory_entries(0, [1])


@pytest.mark.asyncio
async def test_a_channel_list_profile_with_a_write_layout_reads_one_channel() -> None:
    """IC-7300 decodes its own write record (MOR-6205): an empty slot and
    the measured stored reply, with the 1A 00 address on the wire."""
    # Field boundaries of the measured record.
    # fmt: off
    stored = (
        bytes.fromhex("0099")
        + bytes.fromhex("00" "0040191400" "01" "02" "00" "000885" "000885")
        + bytes.fromhex("0040191400" "01" "02" "00" "000885" "000885")
        + b" " * 10
    )
    # fmt: on
    radio = _channel_radio(0x94, "IC-7300", {bytes.fromhex("0099"): stored})
    entries = await radio.read_memory_entries(0, [1, 99])
    assert [(e.channel, e.empty) for e in entries] == [(1, True), (99, False)]
    assert [frame for frame, _ in radio.sent] == [
        bytes.fromhex(f"fefe94e01a0000{channel:02d}fd") for channel in (1, 99)
    ]
    assert {priority for _, priority in radio.sent} == {Priority.BACKGROUND}
    assert entries[1].frequency_hz == 14_194_000
    assert entries[1].mode == "USB"


async def _get(radio: Any, target: str) -> tuple[int, dict]:
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = _MemoryWriter()
    path, _, qs = target.partition("?")
    await server._handle_http(
        writer, "GET", path, {"host": "localhost:8470"}, query=parse_qs(qs)
    )
    return _status_and_json(writer)


@pytest.mark.asyncio
async def test_memories_endpoint_serves_a_page_with_the_profile_bounds() -> None:
    status, body = await _get(_radio(), "/api/v1/memories?group=0&start=0&count=25")
    assert status == 200
    golden = Path(__file__).parent / "fixtures" / "ic705-memory-page.json"
    assert body == json.loads(golden.read_text(encoding="utf-8"))
    assert body["addressing"] == "group_channel"
    assert body["groups"] == {"first": 0, "last": 99}
    assert body["channels"] == {"first": 0, "last": 99}
    empty, entry = body["entries"][3:5]
    assert empty == {"group": 0, "channel": 3, "empty": True, "status": "empty"}
    tx_block = {
        "frequencyHz": 146_940_000,
        "mode": "FM",
        "filter": 1,
        "dataMode": False,
        "duplex": "plus",
        "offsetHz": 600_000,
        "toneMode": "tone",
        "toneCentiHz": 13_650,
        "tsqlCentiHz": 13_650,
        "dtcsCode": 23,
        "dtcsPolarity": 0,
    }
    assert entry == {
        "group": 0,
        "channel": 4,
        "empty": False,
        "status": "stored",
        "name": "TEST RPT",
        "frequencyHz": 146_940_000,
        "mode": "FM",
        "dataMode": False,
        "duplex": "plus",
        "offsetHz": 600_000,
        "toneMode": "tone",
        "toneCentiHz": 13_650,
        "tsqlCentiHz": 13_650,
        "dtcsCode": 23,
        # MOR-3648: what a read-modify-write must not silently lose.
        "filter": 1,
        "dtcsPolarity": 0,
        "split": False,
        "txBlock": tx_block,
    }


@pytest.mark.asyncio
async def test_memories_endpoint_defaults_and_clips_the_page() -> None:
    status, body = await _get(_radio(), "/api/v1/memories")
    assert status == 200
    assert [e["channel"] for e in body["entries"]] == list(range(25))
    status, body = await _get(_radio(), "/api/v1/memories?start=98&count=50")
    assert [e["channel"] for e in body["entries"]] == [98, 99]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "/api/v1/memories?group=100",
        "/api/v1/memories?start=100",
        "/api/v1/memories?count=0",
        "/api/v1/memories?count=51",
        "/api/v1/memories?group=x",
    ],
)
async def test_memories_endpoint_rejects_a_bad_query(target: str) -> None:
    radio = _radio()
    status, body = await _get(radio, target)
    assert (status, body["error"]) == (400, "bad_request")
    assert radio.sent == []  # nothing was sent to the radio


@pytest.mark.asyncio
async def test_memories_endpoint_unsupported_radio_and_missing_radio() -> None:
    status, body = await _get(_radio("IC-7300"), "/api/v1/memories")
    assert (status, body["error"]) == (404, "unsupported")
    status, body = await _get(None, "/api/v1/memories")
    assert (status, body["error"]) == (503, "no_radio")


# --- MOR-6205: the single-channel read without memory_read -------------------
#
# A channel-addressed profile with the data to decode it (IC-7300)
# answers ``count=1``; anything wider stays 404, and a radio with no way
# to read (no [memory] section, no layout) stays 404 too.

# Field boundaries of the measured record.
# fmt: off
_IC7300_ADDR = bytes.fromhex("0099")
_IC7300_STORED = (
    _IC7300_ADDR
    + bytes.fromhex("00" "0040191400" "01" "02" "00" "000885" "000885")
    + bytes.fromhex("0040191400" "01" "02" "00" "000885" "000885")
    + b" " * 10
)
# fmt: on
_IC7300_STORED_ENTRY = {
    "group": 0,
    "channel": 99,
    "empty": False,
    "status": "stored",
    "name": "",
    "frequencyHz": 14_194_000,
    "mode": "USB",
    "dataMode": False,
    "duplex": None,
    "offsetHz": None,
    "toneMode": "off",
    "toneCentiHz": 8_850,
    "tsqlCentiHz": 8_850,
    "dtcsCode": None,
    "filter": 2,
    "dtcsPolarity": None,
    "split": False,
    "txBlock": None,
}


@pytest.mark.asyncio
async def test_memories_endpoint_serves_a_single_channel_without_memory_read() -> None:
    radio = _channel_radio(0x94, "IC-7300", {_IC7300_ADDR: _IC7300_STORED})
    status, body = await _get(radio, "/api/v1/memories?group=0&start=99&count=1")
    assert status == 200
    assert body["addressing"] == "channel"
    assert body["channels"] == {"first": 1, "last": 99}
    assert body["entries"] == [_IC7300_STORED_ENTRY]
    assert radio.sent == [  # the 1A 00 read carries the 2-byte BCD address
        (bytes.fromhex("fefe94e01a000099fd"), Priority.BACKGROUND)
    ]
    json.dumps(body)


@pytest.mark.asyncio
async def test_memories_endpoint_serves_a_single_empty_channel() -> None:
    radio = _channel_radio(0x94, "IC-7300", {})
    status, body = await _get(radio, "/api/v1/memories?start=5&count=1")
    assert status == 200
    assert body["entries"] == [
        {"group": 0, "channel": 5, "empty": True, "status": "empty"}
    ]


@pytest.mark.asyncio
async def test_memories_endpoint_serves_a_single_unreadable_channel() -> None:
    radio = _channel_radio(0x94, "IC-7300", {_IC7300_ADDR: _IC7300_STORED[:-1]})
    status, body = await _get(radio, "/api/v1/memories?start=99&count=1")
    assert status == 200
    assert body["entries"] == [
        {"group": 0, "channel": 99, "empty": False, "status": "unreadable"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target", ["/api/v1/memories", "/api/v1/memories?start=1&count=2"]
)
async def test_memories_endpoint_refuses_a_list_without_memory_read(
    target: str,
) -> None:
    radio = _channel_radio(0x94, "IC-7300", {_IC7300_ADDR: _IC7300_STORED})
    status, body = await _get(radio, target)
    assert (status, body["error"]) == (404, "unsupported")
    assert radio.sent == []  # nothing was sent to the radio


@pytest.mark.asyncio
async def test_memories_endpoint_single_read_maps_a_wrong_slot_to_502() -> None:
    other = _IC7300_STORED[:1] + b"\x05" + _IC7300_STORED[2:]
    radio = _channel_radio(0x94, "IC-7300", {_IC7300_ADDR: other})
    status, body = await _get(radio, "/api/v1/memories?start=99&count=1")
    assert (status, body["error"]) == (502, "memory_read_failed")


@pytest.mark.asyncio
async def test_channel_addressed_journey_fake_answers_the_single_read() -> None:
    """The seam fake's channel-addressed radio answers the single read
    through the real route (MOR-6205) -- the stored slot -- and still
    answers no list."""
    from e2e.memory_journey_web_server import MemoryJourneyRadio

    radio = MemoryJourneyRadio(model="IC-7610", seed=[(0, 5, 14_074_000, "USB")])
    status, body = await _get(radio, "/api/v1/memories?group=0&start=5&count=1")
    assert status == 200
    assert body["addressing"] == "channel"
    assert body["entries"] == [
        {
            "group": 0,
            "channel": 5,
            "empty": False,
            "status": "stored",
            "name": "",
            "frequencyHz": 14_074_000,
            "mode": "USB",
            "dataMode": False,
            "duplex": None,
            "offsetHz": None,
            "toneMode": None,
            "toneCentiHz": None,
            "tsqlCentiHz": None,
            "dtcsCode": None,
            "filter": None,
            "dtcsPolarity": None,
            "split": False,
            "txBlock": None,
        }
    ]
    status, body = await _get(radio, "/api/v1/memories")
    assert (status, body["error"]) == (404, "unsupported")


@pytest.mark.asyncio
async def test_memories_endpoint_single_read_without_decode_data_stays_404() -> None:
    """A profile with no [memory] section (X6100), and one with a section
    but no write record (FTX-1 with the record removed), keep answering
    404 -- and a refused single read sends nothing."""
    radio = _radio("X6100")
    status, body = await _get(radio, "/api/v1/memories?start=1&count=1")
    assert (status, body["error"]) == (404, "unsupported")
    assert radio.sent == []
    radio = _channel_radio(0x94, "IC-7300", {})
    assert radio._profile.memory is not None
    radio._profile = replace(
        radio._profile, memory=replace(radio._profile.memory, write_layout=None)
    )
    status, body = await _get(radio, "/api/v1/memories?start=1&count=1")
    assert (status, body["error"]) == (404, "unsupported")
    assert radio.sent == []


@pytest.mark.asyncio
async def test_memories_endpoint_maps_radio_failures() -> None:
    other = _IC705_GOLDEN[:3] + b"\x05" + _IC705_GOLDEN[4:]
    radio = _radio(answers={(0, 0): other})
    status, body = await _get(radio, "/api/v1/memories?count=1")
    assert (status, body["error"]) == (502, "memory_read_failed")
    radio._connected = False
    status, body = await _get(radio, "/api/v1/memories?count=1")
    assert (status, body["error"]) == (503, "not_connected")
    json.dumps(body)


@pytest.mark.asyncio
async def test_memories_endpoint_serves_an_unreadable_slot_with_the_rest() -> None:
    slot0 = _IC705_GOLDEN[:3] + b"\x00" + _IC705_GOLDEN[4:-1]  # slot 0/0, record cut
    radio = _radio(answers={(0, 0): slot0})
    status, body = await _get(radio, "/api/v1/memories?count=1")
    assert status == 200
    assert body["entries"] == [
        {"group": 0, "channel": 0, "empty": False, "status": "unreadable"}
    ]
    json.dumps(body)


def _reply(radio_addr: int, data: bytes) -> bytes:
    civ = build_civ_frame(CONTROLLER_ADDR, radio_addr, 0x1A, sub=0x00, data=data)
    return wrap_civ_in_udp(civ)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "addr", "group", "replies"),
    [
        ("IC-705", 0xA4, 0, [bytes.fromhex("00000003ff"), _IC705_GOLDEN]),
        (
            "IC-9700",
            0xA2,
            2,
            [
                bytes.fromhex("020001ff"),
                _ic9700_reply(
                    _block(freq="0439000000"), band=2, channel=2, name=b"UHF TEST"
                ),
            ],
        ),
    ],
)
async def test_reads_settle_through_the_real_request_tracker(
    model: str, addr: int, group: int, replies: list[bytes]
) -> None:
    """A 1A 00 read waits for the data reply, not for an ACK (no timeout)."""
    transport = MockTransport()
    radio = IcomRadio("192.168.1.100", timeout=2.0, model=model)
    radio._civ_transport = radio._ctrl_transport = transport
    radio._connected = True
    first = 1 if model == "IC-9700" else 3
    for send, reply in enumerate(replies, start=1):
        transport.queue_response_on_send(send, _reply(addr, reply))
    try:
        entries = await radio.read_memory_entries(group, [first, first + 1])
    finally:
        radio._connected = False
    assert [e.empty for e in entries] == [True, False]
    assert entries[1].name in ("TEST RPT", "UHF TEST")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "addr", "group", "first", "late", "valid", "name"),
    [
        ("IC-705", 0xA4, 0, 3, bytes.fromhex("00000003ff"), _IC705_GOLDEN, "TEST RPT"),
        (
            "IC-9700",
            0xA2,
            2,
            1,
            bytes.fromhex("020001ff"),
            _ic9700_reply(
                _block(freq="0439000000"), band=2, channel=2, name=b"UHF TEST"
            ),
            "UHF TEST",
        ),
    ],
)
async def test_late_memory_reply_does_not_settle_the_next_slot(
    model: str, addr: int, group: int, first: int, late: bytes, valid: bytes, name: str
) -> None:
    transport = MockTransport()
    radio = IcomRadio("radio.invalid", timeout=0.1, model=model)
    radio._civ_transport = radio._ctrl_transport = transport
    radio._connected = True
    try:
        with pytest.raises(TimeoutError, match="CI-V response timed out"):
            await radio.read_memory_entries(group, [first])
        assert len(transport.sent_packets) == 1
        transport.queue_response_on_send(2, _reply(addr, late))
        transport.queue_response_on_send(2, _reply(addr, valid))
        entries = await radio.read_memory_entries(group, [first + 1])
        assert len(transport.sent_packets) == 2
        assert [(e.group, e.channel, e.empty, e.name) for e in entries] == [
            (group, first + 1, False, name)
        ]
    finally:
        radio._connected = False
        await radio._civ_runtime.stop_pump()


@pytest.mark.asyncio
async def test_memories_endpoint_refuses_a_backend_without_a_profile() -> None:
    radio = RigctldClientRadio(host="127.0.0.1", port=0)
    status, body = await _get(radio, "/api/v1/memories")
    assert (status, body["error"]) == (404, "unsupported")


@pytest.mark.asyncio
async def test_memories_endpoint_maps_a_serial_io_failure_to_503() -> None:
    radio = _radio()

    async def broken(frame: bytes, **_: Any) -> CivFrame:
        raise OSError(5, "Input/output error")

    radio._send_civ_raw = broken  # type: ignore[method-assign]
    status, body = await _get(radio, "/api/v1/memories?count=1")
    assert (status, body["error"]) == (503, "not_connected")


def test_the_golden_page_answers_the_typed_wire_contract() -> None:
    """The response shape is a typed contract (``memory_api``'s payload
    TypedDicts), not re-guessed dict keys: the golden document the real
    endpoint serves is checked field by field against them, and the
    consumer DTO (``frontend/src/lib/types/memory-list.ts``) declares the
    same fields."""
    from typing import get_type_hints

    from rigplane.web.memory_api import (
        MemoryBlockPayload,
        MemoryEntryPayload,
        MemoryPagePayload,
        MemoryRangePayload,
    )

    golden = json.loads(
        (Path(__file__).parent / "fixtures" / "ic705-memory-page.json").read_text(
            encoding="utf-8"
        )
    )
    assert set(golden) == set(get_type_hints(MemoryPagePayload))
    assert set(golden["groups"]) == set(get_type_hints(MemoryRangePayload))
    assert set(golden["channels"]) == set(get_type_hints(MemoryRangePayload))
    entry_keys = set(get_type_hints(MemoryEntryPayload))
    for entry in golden["entries"]:
        assert {"group", "channel", "empty"} <= set(entry) <= entry_keys
    stored = next(entry for entry in golden["entries"] if not entry["empty"])
    assert set(stored) == entry_keys
    assert set(stored["txBlock"]) == set(get_type_hints(MemoryBlockPayload))

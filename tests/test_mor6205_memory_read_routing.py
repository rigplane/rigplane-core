"""MOR-6205: CI-V reply routing for memory commands.

Measured on a real IC-7300: ``GET /api/v1/memories?start=99&count=1``
answered 502 (``CI-V response timed out``) although the radio replies to
``1A 00 00 99`` within 20 ms. The shared read-or-write decision counted a
memory read only when the data was 3 or 4 bytes, but a channel-addressed
radio's address is 2 bytes -- the frame was treated as a SET waiting for
FB/FA and the data reply was ignored. The reply matcher had the same
``(3, 4)`` pair, so a reply would not be matched to its channel either.

Both now take the address length from the radio's profile (``[memory]``
addressing) through the one shared ``memory_address_len`` helper: a read
expects a data reply that echoes the address, a clear (address + ``FF``)
and a write (address + record) expect ACK. The bare ``09`` Store also
expects ACK.
"""

from __future__ import annotations

import pytest

from _helpers import CIV_HEADER_SIZE, wrap_civ_in_udp
from test_memory_write_layouts import _CASES, _build, _mem
from test_radio import MockTransport

from rigplane.commands import (
    build_memory_clear,
    build_memory_entry_read,
    build_memory_write,
)
from rigplane.commands._frame import parse_civ_frame
from rigplane.commands._memory_layout import memory_address_len
from rigplane.commands.memory import _encode_memory_address
from rigplane.core.civ import request_key_from_frame
from rigplane.core.types import MemoryEntry
from rigplane.profiles import get_radio_profile
from rigplane.radio import IcomRadio

# The four profiles cover all three addressing kinds: IC-7300 and IC-7610
# are channel-addressed (2 bytes), IC-9700 band-addressed (3 bytes),
# IC-705 group-addressed (4 bytes).
_ROUTING_CASES = ("IC-7300", "IC-7610", "IC-9700", "IC-705")

# The measured wire reply a real IC-7300 sent for empty channel 99
# (MOR-6205 field note): the 2-byte BCD address plus the clear's FF.
_MEASURED_IC7300_EMPTY_99 = bytes.fromhex("FEFEE0941A000099FFFD")


def _radio(model: str) -> IcomRadio:
    radio = IcomRadio("192.168.1.100", timeout=2.0, model=model)
    return radio


@pytest.mark.parametrize("model", _ROUTING_CASES)
def test_read_expects_data_reply_echoing_the_address(model: str) -> None:
    """The real read builder's frame is a data read for every addressing."""
    profile = get_radio_profile(model)
    assert profile.memory is not None
    radio_addr, group, channel = _CASES[model]
    frame = build_memory_entry_read(
        profile.memory,
        group,
        channel,
        to_addr=radio_addr,
        cmd_map=profile.command_map,
    )
    parsed = parse_civ_frame(frame)
    assert (parsed.command, parsed.sub) == (0x1A, 0x00)
    assert parsed.data == _encode_memory_address(profile.memory, group, channel)
    assert _radio(model)._civ_runtime._civ_expects_response(parsed) is True
    key = request_key_from_frame(
        parsed, memory_address_len=memory_address_len(profile.memory)
    )
    assert key.data_prefix == parsed.data


@pytest.mark.parametrize("model", _ROUTING_CASES)
def test_clear_expects_ack(model: str) -> None:
    """The real clear builder's frame (address + FF, or 0x0B) stays a SET."""
    profile = get_radio_profile(model)
    assert profile.memory is not None
    radio_addr, group, channel = _CASES[model]
    frame = build_memory_clear(
        profile.memory,
        group,
        channel,
        to_addr=radio_addr,
        cmd_map=profile.command_map,
    )
    parsed = parse_civ_frame(frame)
    assert _radio(model)._civ_runtime._civ_expects_response(parsed) is False
    key = request_key_from_frame(
        parsed, memory_address_len=memory_address_len(profile.memory)
    )
    assert key.data_prefix == b""


@pytest.mark.parametrize("model", _ROUTING_CASES)
def test_write_expects_ack(model: str) -> None:
    """The real write builder's frame (address + record) stays a SET."""
    profile = get_radio_profile(model)
    assert profile.memory is not None
    frame = parse_civ_frame(_build(model, _mem(model)))
    assert (frame.command, frame.sub) == (0x1A, 0x00)
    assert _radio(model)._civ_runtime._civ_expects_response(frame) is False
    key = request_key_from_frame(
        frame, memory_address_len=memory_address_len(profile.memory)
    )
    assert key.data_prefix == b""


def test_bare_memory_write_expects_ack() -> None:
    profile = get_radio_profile("IC-705")
    radio = _radio("IC-705")
    frame = parse_civ_frame(
        build_memory_write(to_addr=radio._radio_addr, cmd_map=profile.command_map)
    )
    assert (frame.command, frame.sub, frame.data) == (0x09, None, b"")
    assert radio._civ_runtime._civ_expects_response(frame) is False


def test_address_lengths_cover_all_three_kinds() -> None:
    """The shared helper answers 2/3/4 from profile data, nothing else."""
    assert memory_address_len(get_radio_profile("IC-7300").memory) == 2
    assert memory_address_len(get_radio_profile("IC-7610").memory) == 2
    assert memory_address_len(get_radio_profile("IC-9700").memory) == 3
    assert memory_address_len(get_radio_profile("IC-705").memory) == 4


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_single_channel_read_ic7300_settles_on_the_measured_reply() -> None:
    """End to end: channel 99 of the IC-7300 answers the measured bytes.

    The fake transport answers the exact reply the bench radio sent
    (``1A 00 00 99 FF`` for the empty channel 99). Without the fix the
    read waits out the answer window for an ACK and times out; with it
    the data reply settles the read and the slot comes back empty.
    """
    profile = get_radio_profile("IC-7300")
    assert profile.memory is not None
    radio = _radio("IC-7300")
    transport = MockTransport()
    radio._civ_transport = radio._ctrl_transport = transport
    radio._connected = True
    transport.queue_response_on_send(1, wrap_civ_in_udp(_MEASURED_IC7300_EMPTY_99))
    try:
        entries = await radio.read_memory_entries(0, [99])
    finally:
        radio._connected = False
        await radio._civ_runtime.stop_pump()
    assert entries == [MemoryEntry(group=0, channel=99, empty=True)]
    sent = transport.sent_packets[0][CIV_HEADER_SIZE:]
    assert sent == build_memory_entry_read(
        profile.memory,
        0,
        99,
        to_addr=radio._radio_addr,
        cmd_map=profile.command_map,
    )

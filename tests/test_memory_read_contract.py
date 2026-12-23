"""MOR-6209 contract step: unreadable slots, entry status, page fields.

Backend half of the read contract: where a radio that already reads answers
one slot with a record that cannot be decoded, the slot comes back
``unreadable`` and the rest of the page is still read. A reply for another
address still fails the request; a timeout or lost connection still fails
it; the FTX-1 ``?;`` answer still means empty.

``fields`` comes from the profile's memory write layout (IC-705, IC-9700,
IC-7300 from existing ``rigs/*.toml`` data, no model check) and from what
the Yaesu MR/MT codec really carries for the FTX-1.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.backends.yaesu_cat.transport import (
    CatTimeoutError,
    YaesuCatTransport,
)
from rigplane.core.exceptions import CommandError
from rigplane.core.types import MemoryEntry
from rigplane.profiles import get_radio_profile
from rigplane.radio import IcomRadio
from rigplane.rig_loader import load_rig
from rigplane.types import CivFrame
from rigplane.web.memory_api import entry_payload, page_payload
from test_icom_memory_entry import _IC705_GOLDEN, _block, _ic9700_reply
from test_radio import MockTransport

from pathlib import Path

_RIGS_DIR = Path(__file__).parents[1] / "rigs"

_RADIOS: list[IcomRadio] = []


@pytest.fixture(autouse=True)
def _disconnect_radios():
    yield
    for radio in _RADIOS:
        radio._connected = False  # keeps the "collected while connected" warning quiet
    _RADIOS.clear()


def _icom_radio(model: str, answers: dict[bytes, bytes]) -> IcomRadio:
    """A connected radio whose CI-V reads are answered by address bytes."""
    radio = IcomRadio("192.168.1.100", model=model)
    radio._civ_transport = MockTransport()
    radio._ctrl_transport = radio._civ_transport
    radio._connected = True
    _RADIOS.append(radio)

    async def fake_send(frame: bytes, **_: Any) -> CivFrame:
        address = frame[6:-1]
        data = answers.get(address, address + b"\xff")
        return CivFrame(
            0xE0, 0xA4 if model == "IC-705" else 0xA2, 0x1A, 0x00, data, 0x00
        )

    radio._send_civ_raw = fake_send  # type: ignore[method-assign]
    return radio


def _ftx1_radio(
    answers: dict[str, str], *, timeout_on: set[str] | None = None
) -> YaesuCatRadio:
    """A connected FTX-1; a command missing from ``answers`` answers ``?;``."""
    from rigplane.backends.yaesu_cat.transport import CatCommandRejected

    radio = YaesuCatRadio("/dev/null", profile=load_rig(_RIGS_DIR / "ftx1.toml"))
    radio._transport._connected = True

    async def query(command: str, **_: object) -> str:
        if timeout_on and command in timeout_on:
            raise CatTimeoutError("timed out", command=command)
        if command not in answers:
            raise CatCommandRejected("?;", command=command)
        return answers[command]

    radio._transport.query = AsyncMock(spec=YaesuCatTransport.query, side_effect=query)
    return radio


_MR_25 = "MR00025146940000+000000412000"  # FM, tone code 2, simplex
_MT_25 = "MT00025TEST RPT    "


def _mr(chan: str = "00025", mode: str = "4", tone: str = "2") -> str:
    return f"MR{chan}146940000+000000{mode}1{tone}000"


def _mt(chan: str) -> str:
    return f"MT{chan}TEST RPT    "


# --- Icom: a corrupt record of the requested slot is unreadable -----------


@pytest.mark.asyncio
async def test_corrupt_ic705_record_is_unreadable_and_the_page_continues() -> None:
    slot5 = _IC705_GOLDEN[:3] + b"\x05" + _IC705_GOLDEN[4:-1]  # slot 0/5, record cut
    radio = _icom_radio(
        "IC-705",
        {
            bytes.fromhex("00000004"): _IC705_GOLDEN,
            bytes.fromhex("00000005"): slot5,
        },
    )
    entries = await radio.read_memory_entries(0, [3, 4, 5])
    assert entries[0].empty is True
    assert entries[1].name == "TEST RPT"
    assert entries[2] == MemoryEntry(group=0, channel=5, unreadable=True)


@pytest.mark.asyncio
async def test_corrupt_ic9700_record_is_unreadable_and_the_page_continues() -> None:
    good = _ic9700_reply(_block(freq="0439000000"), band=2, channel=2, name=b"UHF TEST")
    reply3 = _ic9700_reply(
        _block(freq="0439000000"), band=2, channel=3, name=b"UHF TEST"
    )
    corrupt = reply3[:3] + b"\x40" + reply3[4:]  # address intact, select byte invalid
    radio = _icom_radio(
        "IC-9700",
        {
            bytes.fromhex("02") + bytes.fromhex("0002"): good,
            bytes.fromhex("02") + bytes.fromhex("0003"): corrupt,
        },
    )
    entries = await radio.read_memory_entries(2, [1, 2, 3])
    assert entries[0].empty is True
    assert entries[1].name == "UHF TEST"
    assert entries[2] == MemoryEntry(group=2, channel=3, unreadable=True)


# --- Icom: a reply for another address still fails the request -------------


@pytest.mark.asyncio
async def test_ic705_reply_for_another_slot_fails_the_request() -> None:
    other = _IC705_GOLDEN[:3] + b"\x05" + _IC705_GOLDEN[4:]  # parses, but slot 0/5
    radio = _icom_radio("IC-705", {bytes.fromhex("00000004"): other})
    with pytest.raises(CommandError, match="answered memory slot 0/5"):
        await radio.read_memory_entries(0, [4])


@pytest.mark.asyncio
async def test_ic705_reply_outside_the_profile_fails_the_request() -> None:
    outside = bytes.fromhex("0100") + bytes.fromhex("0004") + _IC705_GOLDEN[4:]
    radio = _icom_radio("IC-705", {bytes.fromhex("00000004"): outside})
    with pytest.raises(CommandError, match="another memory slot"):
        await radio.read_memory_entries(0, [4])


# --- FTX-1: decode failures are unreadable; ?; stays empty ------------------


@pytest.mark.asyncio
async def test_ftx1_garbled_and_unknown_records_are_unreadable() -> None:
    radio = _ftx1_radio(
        {
            "MR00025;": _MR_25,
            "MT00025;": _MT_25,
            "MR00026;": "MR00026GARBAGE",  # not the MR shape
            "MT00026;": _mt("00026"),
            "MR00027;": _mr(chan="00027", tone="9"),  # no such MR tone code
            "MT00027;": _mt("00027"),
            "MR00028;": _mr(chan="00028", mode="J"),  # unassigned mode letter
            "MT00028;": _mt("00028"),
            # 29 answers ?; to both MR and MT and stays empty.
        }
    )
    entries = await radio.read_memory_entries(0, [25, 26, 27, 28, 29])
    assert entries[0].name == "TEST RPT"
    assert entries[1] == MemoryEntry(group=0, channel=26, unreadable=True)
    assert entries[2] == MemoryEntry(group=0, channel=27, unreadable=True)
    assert entries[3] == MemoryEntry(group=0, channel=28, unreadable=True)
    assert entries[4] == MemoryEntry(group=0, channel=29, empty=True)


@pytest.mark.asyncio
async def test_ftx1_reply_for_another_channel_fails_the_request() -> None:
    radio = _ftx1_radio({"MR00025;": _mr(chan="00026"), "MT00025;": _MT_25})
    with pytest.raises(CommandError, match="another memory channel"):
        await radio.read_memory_entries(0, [25])


@pytest.mark.asyncio
async def test_ftx1_timeout_still_fails_the_request() -> None:
    radio = _ftx1_radio({"MT00025;": _MT_25}, timeout_on={"MR00025;"})
    with pytest.raises(CommandError, match="memory channel 25"):
        await radio.read_memory_entries(0, [25])


# --- Wire contract: status on every entry, fields on every page -------------


def test_entry_status_and_the_unreadable_shape() -> None:
    stored = entry_payload(MemoryEntry(group=0, channel=4, frequency_hz=1, mode="FM"))
    assert stored["status"] == "stored"
    assert (
        entry_payload(MemoryEntry(group=0, channel=3, empty=True))["status"] == "empty"
    )
    unreadable = entry_payload(MemoryEntry(group=0, channel=5, unreadable=True))
    assert unreadable == {
        "group": 0,
        "channel": 5,
        "empty": False,
        "status": "unreadable",
    }


def test_memory_entry_keeps_its_positional_fields() -> None:
    # ``unreadable`` sits after the last field, so a positional call keeps
    # the meaning it had before MOR-6209: the fourth argument is still the
    # frequency, the fifteenth the split flag and the sixteenth the TX block.
    entry = MemoryEntry(
        0,
        4,
        False,
        146_940_000,
        "FM",
        False,
        None,
        None,
        None,
        None,
        None,
        None,
        "TEST RPT",
        1,
        0,
        True,
    )
    assert (
        entry.frequency_hz,
        entry.mode,
        entry.name,
        entry.filter,
        entry.split,
        entry.tx_block,
    ) == (146_940_000, "FM", "TEST RPT", 1, True, None)
    assert entry.unreadable is False


def test_page_fields_come_from_the_profile_layout() -> None:
    ic705 = get_radio_profile("IC-705").memory
    assert ic705 is not None
    full = [
        "name",
        "frequency",
        "mode",
        "filter",
        "dataMode",
        "duplex",
        "offset",
        "toneMode",
        "tone",
        "tsql",
        "dtcs",
        "split",
    ]
    assert page_payload(ic705, 0, [])["fields"] == full
    ic9700 = get_radio_profile("IC-9700").memory
    assert ic9700 is not None
    # ``split`` follows the decoder, which reads a split bit only from the
    # group+channel record and refuses it in the band+channel one
    # (test_icom_memory_entry: test_ic9700_select_byte_has_no_split_flag): a
    # stored IC-9700 record never carries one, so the page must not claim it.
    assert page_payload(ic9700, 2, [])["fields"] == [
        name for name in full if name != "split"
    ]
    # A channel-list Icom layout needs no code change for what its write
    # layout declares: the IC-7300 carries no duplex, offset or DTCS. A
    # split bit is claimed there once the decoder reads one.
    ic7300 = get_radio_profile("IC-7300").memory
    assert ic7300 is not None
    assert page_payload(ic7300, 0, [])["fields"] == [
        "name",
        "frequency",
        "mode",
        "filter",
        "dataMode",
        "toneMode",
        "tone",
        "tsql",
    ]
    # The Yaesu MR/MT codec carries a tone mode but no tone values, no
    # offset and no second block.
    ftx1 = get_radio_profile("FTX-1").memory
    assert ftx1 is not None
    assert page_payload(ftx1, 0, [])["fields"] == [
        "name",
        "frequency",
        "mode",
        "dataMode",
        "duplex",
        "toneMode",
    ]

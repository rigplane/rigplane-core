"""The received-audio frame with a position (MOR-6858)."""

from __future__ import annotations

import pytest

from rigplane.audio.media_clock import MediaSpan
from rigplane.audio.media_wire import TimedRxReader, encode_timed_rx_frame
from rigplane.web.protocol import (
    AUDIO_CODEC_PCM16,
    MSG_TYPE_AUDIO_RX,
    encode_audio_frame,
)


def _frame(generation: int, start: int = 0, *, incarnation: int = 7) -> bytes:
    return encode_timed_rx_frame(
        AUDIO_CODEC_PCM16,
        70_000,
        48_000,
        2,
        20,
        b"\x01\x02\x03\x04",
        incarnation=incarnation,
        generation=generation,
        start=start,
    )


def test_the_layout_is_fixed_and_begins_like_the_old_frame() -> None:
    data = encode_timed_rx_frame(
        AUDIO_CODEC_PCM16,
        70_000,
        48_000,
        2,
        20,
        b"\x01\x02\x03\x04",
        incarnation=0xA1B2C3D4,
        generation=0x1000005,
        start=2**40 + 1,
        concealed=True,
    )
    old = encode_audio_frame(
        MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16, 70_000, 480, 2, 20, b""
    )
    assert data[0] == 0x12
    assert data[1:8] == old[1:8]
    assert (
        data[8:].hex()
        == "d4c3b2a1" + "05000001" + "0100000000010000" + "01000000" + "01020304"
    )

    frame = TimedRxReader().read(data)
    assert frame is not None
    assert (frame.codec, frame.sequence) == (AUDIO_CODEC_PCM16, 70_000 & 0xFFFF)
    assert (frame.sample_rate, frame.channels) == (48_000, 2)
    assert frame.concealed
    assert frame.payload == b"\x01\x02\x03\x04"
    assert frame.span(1) == MediaSpan(frame.generation, 2**40 + 1, 1)


def _generations(reader: TimedRxReader, *frames: bytes) -> list[int | None]:
    read = [reader.read(frame) for frame in frames]
    return [None if frame is None else frame.generation for frame in read]


def test_a_newer_generation_is_larger() -> None:
    first, newer, straggler, newest = _generations(
        TimedRxReader(), _frame(8), _frame(9), _frame(8), _frame(12)
    )
    assert first is not None and newer is not None and newest is not None
    assert straggler == first < newer < newest


@pytest.mark.parametrize("missed", [0x8000, 0x10000, 2**24])
def test_a_long_absence_never_makes_the_station_older(missed: int) -> None:
    """Every loss of unknown length counts one generation, also while we are away."""
    reader = TimedRxReader()
    [before] = _generations(reader, _frame(1))
    reader.connected()
    [after] = _generations(reader, _frame(1 + missed))
    assert before is not None and after is not None and after > before


def test_a_reconnect_to_the_same_station_keeps_the_generation() -> None:
    reader = TimedRxReader()
    before = _generations(reader, _frame(5), _frame(6))
    reader.connected()
    assert _generations(reader, _frame(6), _frame(5)) == before[::-1]


def test_a_restarted_station_is_newer_than_everything_before() -> None:
    reader = TimedRxReader()
    [old] = _generations(reader, _frame(900))
    reader.connected()
    [new, stale] = _generations(reader, _frame(1, incarnation=8), _frame(901))
    assert old is not None and new is not None and new > old
    # A leftover of the station before the restart never mixes with the new one.
    assert stale is None


def test_other_and_broken_messages_are_no_timed_frames() -> None:
    reader = TimedRxReader()
    old = encode_audio_frame(
        MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16, 1, 480, 1, 20, b"\0" * 40
    )
    assert (
        _generations(reader, old, b"", _frame(1)[:28], b"\x13" + _frame(1)[1:])
        == [None] * 4
    )


def test_flags_of_a_later_version_are_ignored() -> None:
    data = bytearray(_frame(1))
    data[24:28] = b"\xfe\xff\xff\xff"
    frame = TimedRxReader().read(bytes(data))
    assert frame is not None and not frame.concealed

"""The received-audio frame that carries its position (type ``0x12``, MOR-6858).

A client that sends ``"rx_timeline": 1`` in ``audio_start`` gets these frames from
a station that knows the field, and today's ``0x10`` from any other. All fields are
little endian; the first eight bytes are those of ``0x10``:

====== ======= ==========================================================
offset type    meaning
====== ======= ==========================================================
0      uint8   ``0x12``
1      uint8   codec, as in ``0x10``
2      uint16  sequence
4      uint16  sample rate / 100
6      uint8   channels
7      uint8   duration in ms, advisory
8      uint32  incarnation: random, one per station process
12     uint16  generation, wrapping
14     uint16  flags; bit 0: the station made this sound up for a lost one
16     uint64  position of the first sample per channel
24             payload
====== ======= ==========================================================

Receivers ignore flags and frame types they do not know.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .media_clock import MediaSpan

__all__ = [
    "MSG_TYPE_AUDIO_RX_TIMED",
    "TimedRxFrame",
    "TimedRxReader",
    "encode_timed_rx_frame",
]

MSG_TYPE_AUDIO_RX_TIMED = 0x12
_HEADER = struct.Struct("<BBHHBBIHHQ")
_CONCEALED = 0x0001


@dataclass(frozen=True, slots=True)
class TimedRxFrame:
    """One frame as its receiver uses it.

    ``generation`` is the receiver's own count: a larger number is newer, over
    wraps, reconnects and station restarts.
    """

    codec: int
    sequence: int
    sample_rate: int
    channels: int
    generation: int
    start: int
    concealed: bool
    payload: bytes

    def span(self, samples: int) -> MediaSpan:
        """Position of the decoded sound; ``samples`` per channel."""
        return MediaSpan(self.generation, self.start, samples)


def encode_timed_rx_frame(
    codec: int,
    sequence: int,
    sample_rate: int,
    channels: int,
    frame_ms: int,
    payload: bytes,
    *,
    incarnation: int,
    generation: int,
    start: int,
    concealed: bool = False,
) -> bytes:
    """Serialize one frame; ``sample_rate`` in Hz."""
    return (
        _HEADER.pack(
            MSG_TYPE_AUDIO_RX_TIMED,
            codec,
            sequence & 0xFFFF,
            sample_rate // 100,
            channels,
            max(1, min(255, frame_ms)),
            incarnation,
            generation & 0xFFFF,
            _CONCEALED if concealed else 0,
            start,
        )
        + payload
    )


class TimedRxReader:
    """Reads the timed frames of one consumer, over all its connections.

    Call :meth:`connected` for every new connection. If the same station process
    answers, its positions go on and playback may keep its place. A restarted
    station gets a newer generation, so playback starts anew by itself.
    """

    def __init__(self) -> None:
        self._incarnation: int | None = None
        self._bound = False
        self._wire_generation = 0
        self._generation = 0

    def connected(self) -> None:
        """A new connection: its first timed frame says which station answers."""
        self._bound = False

    def read(self, data: bytes) -> TimedRxFrame | None:
        """The frame, or ``None`` for anything that is not one for this connection."""
        if len(data) < _HEADER.size or data[0] != MSG_TYPE_AUDIO_RX_TIMED:
            return None
        (
            _type,
            codec,
            sequence,
            rate,
            channels,
            _frame_ms,
            incarnation,
            wire_generation,
            flags,
            start,
        ) = _HEADER.unpack_from(data)
        if not self._bound:
            self._bound = True
            if incarnation != self._incarnation:
                self._incarnation = incarnation
                self._wire_generation = wire_generation
                self._generation += 1
        elif incarnation != self._incarnation:
            return None
        step = (wire_generation - self._wire_generation + 0x8000) % 0x10000 - 0x8000
        generation = self._generation + step
        if step > 0:
            self._wire_generation = wire_generation
            self._generation = generation
        return TimedRxFrame(
            codec=codec,
            sequence=sequence,
            sample_rate=rate * 100,
            channels=channels,
            generation=generation,
            start=start,
            concealed=bool(flags & _CONCEALED),
            payload=data[_HEADER.size :],
        )

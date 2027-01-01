"""Positions of received audio on the source's own timeline (MOR-6858).

The source of received audio stamps each packet once, before encoding and before
the first queue that can drop it. Whatever is lost later leaves a visible gap in
the positions, so a consumer can put the rest where it belongs.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass

__all__ = ["CaptureStream", "MediaClock", "MediaSpan"]

# One counter for the process: a stream rebuilt after a radio reconnect never
# reuses a generation, whoever creates its clock.
_generations = itertools.count(1)


@dataclass(frozen=True, slots=True)
class MediaSpan:
    """Where a packet's samples are.

    Attributes:
        generation: Timeline the position belongs to. Positions of different
            generations have no known distance; the larger number is newer.
        start: Index of the first sample per channel, at the stream's rate.
        samples: Samples per channel. A concealed packet may cover fewer than
            its payload holds.
    """

    generation: int
    start: int
    samples: int


@dataclass(frozen=True, slots=True)
class CaptureStream:
    """The open device stream behind a USB capture, as its driver reports it."""

    generation: int
    frame_ms: int


class MediaClock:
    """Assigns positions to the audio one source emits."""

    def __init__(self) -> None:
        self._generation = next(_generations)
        self._next = 0
        self._stream: CaptureStream | None = None
        self._broken = False

    def take(self, samples: int) -> MediaSpan:
        """Position of the next ``samples`` emitted samples."""
        span = MediaSpan(self._generation, self._next, samples)
        self._next += samples
        return span

    def skip(self, samples: int) -> None:
        """A gap of known length: time passed and nothing was emitted."""
        self._next += samples

    def restart(self) -> None:
        """A gap of unknown length: start a new generation."""
        self._generation = next(_generations)
        self._next = 0
        self._broken = False

    def take_frame(
        self, stream: CaptureStream | None, sample_rate: int, samples: int
    ) -> MediaSpan | None:
        """Position of one frame of a USB capture.

        ``samples`` is what the frame really holds per channel at the labelled
        channel count. The driver cuts frames of ``sample_rate * frame_ms //
        1000`` samples (220 at 44.1 kHz and 5 ms), so that count is exact. A
        frame of any other length has no honest position: it gets none, and
        the next honest frame starts a new generation. A replaced stream
        restarts the clock, since nobody knows how long the device was closed.
        """
        if self._stream is not None and stream != self._stream:
            self.restart()
        self._stream = stream
        frame_ms = 20 if stream is None else stream.frame_ms
        if samples != sample_rate * frame_ms // 1000:
            self._broken = True
            return None
        if self._broken:
            self.restart()
        return self.take(samples)

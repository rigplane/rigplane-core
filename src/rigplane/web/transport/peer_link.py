"""Which commands of a remote peer crossed a break of its link (MOR-6982).

After a network cut everything that waited in the data channels arrives in one
burst, and commands seconds old would run. The client stamps what it sends with
its own monotonic clock; a :class:`PeerLink` knows when the peer was silent and
judges each stamped message when it arrives. Clocks are never compared: only
the difference ``arrival - stamp`` is used.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from typing import Final, NamedTuple

__all__ = ["Arrival", "PeerLink"]

#: A peer that answers sound or spectrum was never silent for more than 0.12 s
#: (5 % loss). What the station sends into the silence proves nothing: without
#: answers it stops after a few packets.
_BUSY_BREAK_S: Final = 0.5
#: Heard so often in the last second before the silence, the peer was busy.
_BUSY_PACKETS: Final = 10
_BUSY_WINDOW_S: Final = 1.0
#: Without sound and spectrum a healthy peer was silent for up to 1.4 s.
_QUIET_BREAK_S: Final = 2.0
#: A fresh command may itself end a silence, so crossing one is not enough.
_STALE_AGE_S: Final = 0.3
#: The two clocks drift apart: the offset is the smallest one seen lately.
_OFFSET_WINDOW_S: Final = 60.0
#: Without a sample for so long nothing is known about breaks.
_SAMPLE_LOST_S: Final = 1.0


class Arrival(NamedTuple):
    """What a stamp says about the message it came with."""

    age_ms: int
    stale: bool


class PeerLink:
    """The breaks and the clock offset of one peer, shared by its channels."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._received = 0
        self._heard_at = clock()
        #: ``(time, packets received)`` of the last second it was heard in.
        self._heard: deque[tuple[float, int]] = deque()
        self._in_break = False
        self._break_ended_at: float | None = None
        self._sampled_at: float | None = None
        #: ``(arrival, arrival - stamp)``, offsets rising: the first is the smallest.
        self._offsets: deque[tuple[float, float]] = deque()

    def sample(self, received: int) -> None:
        """Take the count of the peer's packets; called about ten times a second."""
        now = self._sampled_at = self._clock()
        if received != self._received:
            if self._in_break:
                self._in_break = False
                self._break_ended_at = now
            self._received = received
            self._heard_at = now
            self._heard.append((now, received))
            while now - self._heard[0][0] > _BUSY_WINDOW_S:
                self._heard.popleft()
            return
        busy = bool(self._heard) and received - self._heard[0][1] >= _BUSY_PACKETS
        if now - self._heard_at >= (_BUSY_BREAK_S if busy else _QUIET_BREAK_S):
            self._in_break = True

    def judge(self, stamp_ms: int) -> Arrival | None:
        """Judge the message with this stamp, which arrives now.

        ``None`` when the counters are not being read: the message then counts
        as one without a stamp.
        """
        now = self._clock()
        offset = now - stamp_ms / 1000
        while self._offsets and self._offsets[-1][1] >= offset:
            self._offsets.pop()
        self._offsets.append((now, offset))
        while now - self._offsets[0][0] > _OFFSET_WINDOW_S:
            self._offsets.popleft()
        if self._sampled_at is None or now - self._sampled_at > _SAMPLE_LOST_S:
            return None
        age = offset - self._offsets[0][1]
        # The first messages after a break come before the next sample.
        ended_at = now if self._in_break else self._break_ended_at
        crossed = ended_at is not None and now - age < ended_at
        return Arrival(round(age * 1000), crossed and age >= _STALE_AGE_S)

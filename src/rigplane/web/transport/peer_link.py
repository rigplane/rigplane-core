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

#: While it gets sound or spectrum a healthy peer answers all the time: it was
#: never silent for more than 0.12 s (5 % loss).
_MEDIA_BREAK_S: Final = 0.5
#: Frames come more often than this while a stream is on.
_MEDIA_GAP_S: Final = 0.3
#: Without sound and spectrum it was silent for up to 1.4 s.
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
        #: When the peer was last heard, up to one sample early: no silence is
        #: measured too short.
        self._heard_at = clock()
        #: Since when, and when last, there was a media frame for the peer.
        self._media_since = self._media_at = float("-inf")
        self._in_break = False
        self._break_ended_at: float | None = None
        self._sampled_at: float | None = None
        self._stamped_at: float | None = None
        #: ``(arrival, arrival - stamp)``, offsets rising: the first is the smallest.
        self._offsets: deque[tuple[float, float]] = deque()

    def offer_media(self) -> None:
        """Note a sound or spectrum frame for the peer, sent or skipped."""
        now = self._clock()
        if now - self._media_at > _MEDIA_GAP_S:
            self._media_since = now
        self._media_at = now

    def sample(self, received: int) -> None:
        """Take the count of the peer's packets; called about 50 times a second."""
        now = self._clock()
        last_sample = self._sampled_at
        if last_sample is None or self._samples_lost(now):
            last_sample = self._heard_at = now  # what came meanwhile is not known
        self._sampled_at = now
        self._watch(now)
        if received != self._received:
            if self._in_break:
                self._in_break = False
                self._break_ended_at = now
            self._received = received
            self._heard_at = last_sample

    def _samples_lost(self, now: float) -> bool:
        return self._sampled_at is None or now - self._sampled_at > _SAMPLE_LOST_S

    def _watch(self, now: float) -> None:
        if now - self._heard_at >= _QUIET_BREAK_S or (
            now - self._media_at <= _MEDIA_GAP_S
            and now - max(self._heard_at, self._media_since) >= _MEDIA_BREAK_S
        ):
            self._in_break = True

    def judge(self, stamp_ms: int) -> Arrival | None:
        """Judge the message with this stamp, which arrives now.

        ``None`` when nothing can be told: the counters are not being read, or
        no earlier stamp shows the offset. The message then counts as one
        without a stamp.
        """
        now = self._clock()
        known = (
            self._stamped_at is not None and now - self._stamped_at <= _OFFSET_WINDOW_S
        )
        self._stamped_at = now
        offset = now - stamp_ms / 1000
        while self._offsets and self._offsets[-1][1] >= offset:
            self._offsets.pop()
        self._offsets.append((now, offset))
        while now - self._offsets[0][0] > _OFFSET_WINDOW_S:
            self._offsets.popleft()
        if not known or self._samples_lost(now):
            return None
        age = offset - self._offsets[0][1]
        # The first messages after a break come before the next sample.
        self._watch(now)
        ended_at = now if self._in_break else self._break_ended_at
        crossed = ended_at is not None and now - age < ended_at
        return Arrival(round(age * 1000), crossed and age >= _STALE_AGE_S)

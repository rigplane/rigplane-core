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
#: What waited in a break has arrived by so long after it.
_BURST_S: Final = 2.0


class Arrival(NamedTuple):
    """What a stamp says about the message it came with.

    ``age_ms`` is ``None`` when it is not known, see :meth:`PeerLink.judge`.
    """

    age_ms: int | None
    stale: bool


class PeerLink:
    """The breaks and the clock offset of one peer, shared by its channels."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._heard_at: float | None = None
        #: Since when, and when last, there was a media frame for the peer.
        self._media_since = self._media_at = float("-inf")
        self._in_break = False
        self._break_ended_at = float("-inf")
        #: Since when, and when last, there was a stamp at least once a window.
        self._stamped_since = self._stamped_at = float("-inf")
        #: ``(arrival, arrival - stamp)``, offsets rising: the first is the smallest.
        self._offsets: deque[tuple[float, float]] = deque()

    def offer_media(self) -> None:
        """Note a sound or spectrum frame for the peer, sent or skipped."""
        now = self._clock()
        if now - self._media_at > _MEDIA_GAP_S:
            self._media_since = now
        self._media_at = now
        self._watch(now)

    def heard(self) -> None:
        """Note a packet from the peer, before what it carries is handled."""
        now = self._clock()
        self._watch(now)
        if self._in_break:
            self._in_break = False
            self._break_ended_at = now
        self._heard_at = now

    def _watch(self, now: float) -> None:
        if self._heard_at is not None and (
            now - self._heard_at >= _QUIET_BREAK_S
            or (
                now - self._media_at <= _MEDIA_GAP_S
                and now - max(self._heard_at, self._media_since) >= _MEDIA_BREAK_S
            )
        ):
            self._in_break = True

    def judge(self, stamp_ms: int) -> Arrival | None:
        """Judge the message with this stamp, which arrives now.

        ``None`` when nothing can be told: no earlier stamp shows the offset.
        The message then counts as one without a stamp. Right after a break it
        is stale instead: it may have waited in it, and so may every stamp
        that came with it, also over the next break.
        """
        now = self._clock()
        first = now - self._stamped_at > _OFFSET_WINDOW_S
        if first:
            self._stamped_since = now
        self._stamped_at = now
        offset = now - stamp_ms / 1000
        while self._offsets and self._offsets[-1][1] >= offset:
            self._offsets.pop()
        self._offsets.append((now, offset))
        while now - self._offsets[0][0] > _OFFSET_WINDOW_S:
            self._offsets.popleft()
        if self._heard_at is None:
            return None  # the peer's packets are not being noted
        ended_at = self._break_ended_at
        if self._stamped_since >= ended_at and now - ended_at <= _BURST_S:
            # Its offset may hold the time it waited: it shows nothing for the next.
            self._stamped_at = float("-inf")
            self._offsets.clear()
            return Arrival(None, stale=True)
        if first:
            return None
        age = offset - self._offsets[0][1]
        return Arrival(round(age * 1000), now - age < ended_at and age >= _STALE_AGE_S)

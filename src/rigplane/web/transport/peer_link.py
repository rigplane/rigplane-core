"""One peer's link-break memory for the stale-command rule (MOR-6982).

A remote operator's client reaches the station over WebRTC data channels.
After a network cut of 1-5 s everything that waited in the channels arrives
in one burst, and commands seconds old would run. A :class:`PeerLink`
remembers one peer connection's breaks from its DTLS packet counters and
judges each stamped command when it arrives: a command sent before the end
of the latest break, received at or after that end, with an age of 0.3 s
or more is refused.

Pure logic with an injected clock: ``sample()`` takes the cumulative
``(packetsReceived, packetsSent)`` counters, ``note_stamp()`` records a
command's send mark, and ``is_stale()`` judges it. One instance lives per
peer session, shared by all channels of the peer.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Callable, Final

__all__ = ["PeerLink"]

#: Silence that opens a break while traffic flows (ten packets sent, none
#: received): the link carried on without the peer.
_BREAK_LOADED_SILENCE_S: Final = 0.5
#: Packets sent during the silence that make it a loaded one.
_BREAK_LOADED_PACKETS: Final = 10
#: Silence that opens a break on a quiet link.
_BREAK_QUIET_SILENCE_S: Final = 2.0
#: A command sent before the latest break ended counts as stale from here.
_STALE_AGE_S: Final = 0.3
#: How long a send-offset sample stays valid. Clocks drift, so the offset
#: is the smallest ``(arrival - stamp)`` seen in this window, never an
#: all-time minimum.
_OFFSET_WINDOW_S: Final = 60.0


class PeerLink:
    """Breaks and send stamps of one peer connection.

    ``clock`` is the seconds clock (defaults to :func:`time.monotonic`);
    tests inject a virtual one. All stamps are the client's monotonic
    milliseconds, which are never compared across machines: only the
    ``(arrival - stamp)`` difference ever enters the offset window, and
    only the estimated send time (``stamp + offset``) is compared with
    break ends.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = time.monotonic if clock is None else clock
        now = self._clock()
        self._rx = 0
        self._tx = 0
        self._last_rx_at = now
        self._tx_at_last_rx = 0
        #: When the current silence began; ``None`` while receipts arrive.
        self._break_start: float | None = None
        #: End of the latest completed break; ``None`` before the first.
        self._break_end: float | None = None
        #: Recent ``(arrival, arrival - stamp)`` samples, oldest first.
        self._offsets: deque[tuple[float, float]] = deque()

    def sample(self, received: int, sent: int) -> None:
        """Fold one cumulative ``(packetsReceived, packetsSent)`` reading in.

        Any receipt movement ends an open break; an unbroken silence that
        qualifies opens one. The session manager calls this about ten
        times a second from the peer's DTLS counters.
        """
        now = self._clock()
        if received != self._rx:
            if self._break_start is not None:
                self._break_end = now
                self._break_start = None
            self._last_rx_at = now
            self._tx_at_last_rx = sent
        elif self._break_start is None:
            silence = now - self._last_rx_at
            if silence >= _BREAK_QUIET_SILENCE_S or (
                silence >= _BREAK_LOADED_SILENCE_S
                and sent - self._tx_at_last_rx >= _BREAK_LOADED_PACKETS
            ):
                self._break_start = self._last_rx_at
        self._rx, self._tx = received, sent

    def note_stamp(self, ms: int) -> None:
        """Record one command's send mark for the send-offset window."""
        now = self._clock()
        self._offsets.append((now, now - ms / 1000.0))
        self._evict(now)

    def is_stale(self, ms: int) -> bool:
        """Whether a command sent at ``ms`` (client monotonic ms) is stale.

        Stale means its send time is before the end of the latest break,
        it arrived at or after that end, and its age is 0.3 s or more. A
        silence that already qualifies as a break counts as the break
        whose end is now, so a command in the first burst — before the
        next sample sees the counters move — still judges against it. A
        fresh command that itself ends a silence is never stale: with no
        history its own sample seeds the window, and against history its
        age stays under the bar. Without any break there is nothing to be
        stale against.
        """
        now = self._clock()
        self._evict(now)
        if not self._offsets:
            self._offsets.append((now, now - ms / 1000.0))
            return False
        offset = min(seen for _, seen in self._offsets)
        if (now - ms / 1000.0) - offset < _STALE_AGE_S:
            return False
        end = now if self._break_start is not None else self._break_end
        if end is None:
            return False
        return ms / 1000.0 + offset < end

    def age_ms(self, ms: int) -> float:
        """The command's age in ms: ``(arrival - stamp) - offset``.

        Call after :meth:`note_stamp`, so the window holds the sample.
        ``0.0`` with no history.
        """
        now = self._clock()
        self._evict(now)
        if not self._offsets:
            return 0.0
        offset = min(seen for _, seen in self._offsets)
        return ((now - ms / 1000.0) - offset) * 1000.0

    def _evict(self, now: float) -> None:
        """Drop send-offset samples older than the window."""
        while self._offsets and now - self._offsets[0][0] > _OFFSET_WINDOW_S:
            self._offsets.popleft()

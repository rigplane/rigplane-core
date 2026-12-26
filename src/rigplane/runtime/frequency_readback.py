"""Bounded frequency readback for native tuning writes, and the put-back guard.

The read side (:class:`FrequencyReadback`) settles a just-written value.
The write side (:class:`FrequencyPutbackGuard`) holds a write that returns
to a previously held frequency until the radio is past dropping it
(MOR-6728): some firmware acknowledges such a write and reports it back at
once while still sitting on the first value, so sending it early both loses
the write and leaves the readback lying. The guard is the ONE shared
mechanism every CI-V frequency write path consults — not a per-radio
branch: whether a link waits, and how long, is profile data
(``[vfo].putback_settle_seconds_by_transport``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from rigplane.core.exceptions import CommandError

_READBACK_ATTEMPTS = 5
_READBACK_RETRY_S = 0.05

# How many departed frequencies each receiver remembers. Two is the live shape
# (A -> B -> A); a few more cover the chain case (A -> B -> C -> A, where
# the radio may still be on A) without growing state per tune.
_PUTBACK_HISTORY_PER_VFO = 8


class FrequencyReadback:
    @staticmethod
    async def settle(
        requested: int,
        read: Callable[[], Awaitable[int]],
    ) -> int:
        """Return a match or the last sample."""
        observed = await read()
        for _ in range(_READBACK_ATTEMPTS - 1):
            if observed == requested:
                break
            await asyncio.sleep(_READBACK_RETRY_S)
            observed = await read()
        return observed


class FrequencyWriteDroppedError(CommandError):
    """A frequency write that never reached the wire (MOR-6728).

    Raised instead of returning a value the radio never took, so no caller
    can publish or cache a dropped frequency as current. ``reason`` names
    the outcome: ``"superseded"`` (a newer write for the same receiver
    arrived while this one was held — latest wins) or ``"transmitting"``
    (the write would have had to wait out a put-back while our own
    transmission is keyed, which would park a PTT release behind it —
    so it is dropped instead).
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class FrequencyPutbackGuard:
    """Hold a put-back frequency write until the radio will take it (MOR-6728).

    One history per receiver for "the selected VFO" — callers key by
    receiver (``"rx0"`` for the selected VFO, ``"rx1"`` for the
    unselected one), never by A/B slot: the slot the selected VFO lives in
    is resolved on every write and remembered nowhere, so a slot key would
    miss writes it must judge.

    History changes only when a write actually goes out: :meth:`note_sent`
    records the departure stamped with the send-time clock, and a dropped
    (superseded) write changes nothing. The wait (:meth:`hold_for_putback`)
    holds no lock and parks no queue entry: while held, a newer frequency
    for the same receiver replaces the held one at once (the held write
    reports the drop and never reaches the wire — latest wins, as in the
    web command queue's tuning supersede).

    The wait runs on the event loop's clock — the same clock
    :func:`asyncio.sleep` follows, so virtual-clock tests drive it without
    real sleeps.
    """

    def __init__(self) -> None:
        self._current: dict[str, int] = {}
        self._departed: dict[str, dict[int, float]] = {}
        self._generation: dict[str, int] = {}

    def reset(self) -> None:
        """Forget every receiver (a new CI-V generation knows no history).

        A reset also releases in-flight holds: their generation no longer
        matches, so they report superseded and never reach the wire.
        """
        self._current.clear()
        self._departed.clear()
        self._generation.clear()

    def note_observed(self, key: str, freq_hz: int) -> None:
        """Record a VFO value observed without writing it.

        The previous value of a first write after connect comes from what
        is already observed (a WSJT-X cycle reads the frequency, writes
        +55, writes it back), never only from our own earlier writes.
        """
        current = self._current.get(key)
        if current is None:
            self._current[key] = freq_hz
        elif current != freq_hz:
            self._departed.setdefault(key, {})[current] = _loop_now()
            self._trim(key)
            self._current[key] = freq_hz

    def would_hold(
        self,
        key: str,
        freq_hz: int,
        *,
        observed_hz: int | None,
    ) -> bool:
        """Whether :meth:`hold_for_putback` would wait for this write.

        Pure read-only peek: answers the put-back question without
        changing any history, so seats can decide a drop (e.g. while our
        own transmission is keyed) before occupying the lane.
        """
        current = self._current.get(key)
        if current is None:
            current = observed_hz
            if current is None:
                return False
        if current == freq_hz:
            return False
        return freq_hz in self._departed.get(key, {})

    async def hold_for_putback(
        self,
        key: str,
        freq_hz: int,
        *,
        delay_s: float | None,
        observed_hz: int | None,
    ) -> bool:
        """Wait out a put-back, or report it superseded.

        Args:
            key: The receiver this write addresses (``"rx0"`` for the
                selected VFO, ``"rx1"`` for the unselected one).
            freq_hz: The frequency about to be written.
            delay_s: The profile's put-back settle time for this link, or
                ``None`` when this link waits nowhere: the write goes out
                at once and nothing is tracked.
            observed_hz: The frequency the VFO is believed to be on (state
                store leaf, best effort), used only as the baseline when
                this receiver has no history yet in this generation.

        Returns:
            ``True`` — write now (and record it with :meth:`note_sent`
            when it goes out). ``False`` — a newer write for this
            receiver arrived while held, or the history was forgotten
            (a select, a new CI-V generation): drop this one, change
            nothing, do not write.

        Only the baseline is adopted here (a receiver with no history
        yet); the departure is stamped by :meth:`note_sent` when the
        write actually goes out — never at request time.
        """
        if delay_s is None:
            return True
        generation = self._generation.get(key, 0) + 1
        self._generation[key] = generation
        current = self._current.get(key)
        if current is None and observed_hz is not None:
            current = observed_hz
            self._current[key] = observed_hz
        departed_at = self._departed.get(key, {}).get(freq_hz)
        if departed_at is None:
            return True
        deadline = departed_at + delay_s
        while True:
            remaining = deadline - _loop_now()
            if remaining <= 0:
                break
            await asyncio.sleep(remaining)
            if self._generation.get(key, 0) != generation:
                return False
        return self._generation.get(key, 0) == generation

    def current_generation(self, key: str) -> int:
        """The newest write generation seen for ``key`` (supersede token).

        A caller that held the lane across awaits captures this right
        after its own hold and compares it again before sending: any
        difference means a newer write arrived in between, and the held
        one must drop instead of reaching the wire stale.
        """
        return self._generation.get(key, 0)

    def note_sent(self, key: str, freq_hz: int) -> None:
        """Record a write that reached the wire, stamped with send time.

        Call after the wait, right before the send. A write that never
        goes out (superseded, dropped) must not call this: its history
        stays exactly as it was.
        """
        current = self._current.get(key)
        if current is None:
            self._current[key] = freq_hz
            return
        if current != freq_hz:
            self._departed.setdefault(key, {})[current] = _loop_now()
            self._trim(key)
            self._current[key] = freq_hz

    def _trim(self, key: str) -> None:
        """Keep the departure history bounded (oldest first)."""
        history = self._departed.get(key)
        if history is None:
            return
        while len(history) > _PUTBACK_HISTORY_PER_VFO:
            history.pop(min(history, key=history.__getitem__))


def _loop_now() -> float:
    """The event loop's clock: real time in production, virtual in tests."""
    return asyncio.get_running_loop().time()

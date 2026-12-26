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

_READBACK_ATTEMPTS = 5
_READBACK_RETRY_S = 0.05

# How many departed frequencies each VFO remembers. Two is the live shape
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


class FrequencyPutbackGuard:
    """Hold a put-back frequency write until the radio will take it (MOR-6728).

    Per-VFO history of (frequency, departed-at) pairs on the event loop's
    clock — the same clock :func:`asyncio.sleep` follows, so virtual-clock
    tests drive it without real sleeps. :meth:`wait_before_write` returns
    ``True`` when the caller may write at once and ``False`` when a newer
    write for the same VFO arrived while this one was held: the held write
    is dropped and must NOT reach the wire (latest wins, as in the web
    command queue's tuning supersede).

    The wait holds no lock and parks no queue entry: while held, the VFO's
    other commands — PTT release above all — proceed as usual, and a newer
    frequency for the same VFO replaces the held one at once. A key-down
    issued after the put-back by the same client still cannot overtake it:
    both ride the client's own serialization (the rigctld per-client
    execution chain, the web poller's ordered queue turn), and the put-back
    occupies its own slot there until the write is out.
    """

    def __init__(self) -> None:
        self._current: dict[str, int] = {}
        self._departed: dict[str, dict[int, float]] = {}
        self._generation: dict[str, int] = {}

    def reset(self) -> None:
        """Forget every VFO (a new CI-V generation knows no history)."""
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

    async def wait_before_write(
        self,
        key: str,
        freq_hz: int,
        *,
        delay_s: float | None,
        observed_hz: int | None,
    ) -> bool:
        """Wait out a put-back, or report it superseded.

        Args:
            key: The VFO this write addresses (one namespace per write
                path: slot, main, or selected/unselected — callers keep
                their own keys distinct).
            freq_hz: The frequency about to be written.
            delay_s: The profile's put-back settle time for this link, or
                ``None`` when this link waits nowhere: the write goes out
                at once and nothing is tracked.
            observed_hz: The frequency the VFO is believed to be on (state
                store leaf, best effort), used only when this VFO has no
                write/observation history yet in this generation.

        Returns:
            ``True`` — write now. ``False`` — a newer write for this VFO
            arrived while held; drop this one and do not write.
        """
        if delay_s is None:
            return True
        generation = self._generation.get(key, 0) + 1
        self._generation[key] = generation
        current = self._current.get(key)
        if current is None and observed_hz is not None:
            current = observed_hz
            self._current[key] = observed_hz
        if current is not None and current != freq_hz:
            self._departed.setdefault(key, {})[current] = _loop_now()
            self._trim(key)
            self._current[key] = freq_hz
        elif current is None:
            self._current[key] = freq_hz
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

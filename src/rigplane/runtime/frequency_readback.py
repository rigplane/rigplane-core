"""Bounded frequency readback for native tuning writes, and the put-back guard."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from rigplane.core.exceptions import CommandError

_READBACK_ATTEMPTS = 5
_READBACK_RETRY_S = 0.05

#: Called when a frequency write of this context starts waiting. A serial
#: command consumer sets it so that nothing queues up behind the wait.
putback_hold_listener: ContextVar[Callable[[], None] | None] = ContextVar(
    "putback_hold_listener", default=None
)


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


class FrequencyWriteSupersededError(CommandError):
    """A waiting frequency write was overtaken; it was not sent."""


class FrequencyPutbackGuard:
    """History of one receiver's selected VFO frequency (MOR-6728).

    Some firmware acknowledges a write that returns to a just-left frequency,
    reads it back, and does not apply it. Such a write waits until the radio's
    settle time (profile data) has passed since that frequency was left. The
    wait holds no lock. Times are the event loop's clock.
    """

    def __init__(self) -> None:
        self._sent_hz: int | None = None
        self._left_at: dict[int, float] = {}
        self._waiting: asyncio.Event | None = None

    async def wait_before_write(self, freq_hz: int, *, settle_s: float) -> bool:
        """Sleep until ``freq_hz`` may be written; ``True`` if it slept.

        Every call replaces a write that is still waiting.

        Raises:
            FrequencyWriteSupersededError: a newer call replaced this one while
                it slept. A call that does not sleep never raises.
        """
        if self._waiting is not None:
            self._waiting.set()
            self._waiting = None
        left_at = self._left_at.get(freq_hz)
        if left_at is None:
            return False
        remaining = left_at + settle_s - asyncio.get_running_loop().time()
        if remaining <= 0:
            return False
        replaced = self._waiting = asyncio.Event()
        listener = putback_hold_listener.get()
        if listener is not None:
            listener()
        try:
            async with asyncio.timeout(remaining):
                await replaced.wait()
        except TimeoutError:
            pass
        finally:
            if self._waiting is replaced:
                self._waiting = None
        if replaced.is_set():
            raise FrequencyWriteSupersededError(
                f"frequency {freq_hz} Hz not sent: a newer frequency replaced it"
            )
        return True

    def note_write(
        self, freq_hz: int, *, observed_hz: int | None, settle_s: float
    ) -> None:
        """Record a write as it is sent: what it replaces is left now.

        ``observed_hz`` covers what the VFO holds without our writing it (the
        first write after connect, a turn of the radio's own dial).
        """
        now = asyncio.get_running_loop().time()
        self._left_at = {
            hz: at for hz, at in self._left_at.items() if now - at < settle_s
        }
        for left_hz in (self._sent_hz, observed_hz):
            if left_hz is not None:
                self._left_at[left_hz] = now
        self._left_at.pop(freq_hz, None)
        self._sent_hz = freq_hz

"""The wait between a backend's own reconnect tries, which can be cut short."""

from __future__ import annotations

import asyncio

__all__ = ["ReconnectPause"]


class ReconnectPause:
    """MOR-6465: a release owed at shutdown does not wait out a long backoff.

    ``cut`` only ends the waits under way. The loop that waits stays the one
    owner of the reconnect and makes its next try at once.
    """

    def __init__(self) -> None:
        self._waits: dict[asyncio.Future[None], bool] = {}
        self._skip_next = False

    async def wait(self, delay: float, *, busy_cooldown: bool = False) -> None:
        can_try_now = delay > 0 and not busy_cooldown
        if can_try_now and self._skip_next:
            self.clear_pending_skip()
            return
        sleep = asyncio.ensure_future(asyncio.sleep(delay))
        self._waits[sleep] = can_try_now
        try:
            await asyncio.wait({sleep})
        finally:
            cut = self._waits.pop(sleep, None) is None
            sleep.cancel()
        if not cut:
            sleep.result()

    def try_now(self) -> None:
        """End active retry pauses or skip the next, preserving busy cooldowns."""
        waits = [
            sleep
            for sleep, can_try_now in self._waits.items()
            if can_try_now and not sleep.done()
        ]
        if not waits:
            self._skip_next = True
        for sleep in waits:
            del self._waits[sleep]
            sleep.cancel()

    def clear_pending_skip(self) -> None:
        self._skip_next = False

    def cut(self) -> None:
        waits, self._waits = self._waits, {}
        for sleep in waits:
            sleep.cancel()

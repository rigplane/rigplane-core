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
        self._waits: set[asyncio.Future[None]] = set()

    async def wait(self, delay: float) -> None:
        sleep = asyncio.ensure_future(asyncio.sleep(delay))
        self._waits.add(sleep)
        try:
            await asyncio.wait({sleep})
        finally:
            cut = sleep not in self._waits
            self._waits.discard(sleep)
            sleep.cancel()
        if not cut:
            sleep.result()

    def cut(self) -> None:
        waits, self._waits = self._waits, set()
        for sleep in waits:
            sleep.cancel()

"""Bounded frequency readback for native tuning writes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

_READBACK_ATTEMPTS = 5
_READBACK_RETRY_S = 0.05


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

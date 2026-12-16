"""Bounded frequency readback for native tuning writes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

_READBACK_ATTEMPTS = 5
_READBACK_RETRY_S = 0.05


@dataclass(slots=True)
class _PendingReadbacks:
    requests: dict[object, None] = field(default_factory=dict)
    resolved_slot: str | None = None


class FrequencyReadback:
    """Track overlapping verification requests for each independent target."""

    def __init__(self) -> None:
        self._pending: dict[Hashable, _PendingReadbacks] = {}

    @contextmanager
    def request(
        self, target: Hashable
    ) -> Iterator[tuple[_PendingReadbacks, Callable[[], bool]]]:
        pending = self._pending.setdefault(target, _PendingReadbacks())
        request = object()
        pending.requests[request] = None
        try:
            yield pending, lambda: next(reversed(pending.requests)) is not request
        finally:
            del pending.requests[request]
            if not pending.requests:
                del self._pending[target]

    @staticmethod
    async def settle(
        requested: int,
        read: Callable[[], Awaitable[int]],
        *,
        superseded: Callable[[], bool] | None = None,
    ) -> int | None:
        """Return a match or the last sample, or None for a superseded request."""
        observed = None
        for attempt in range(_READBACK_ATTEMPTS):
            if superseded is not None and superseded():
                return None
            observed = await read()
            if superseded is not None and superseded():
                return None
            if observed == requested:
                break
            if attempt + 1 < _READBACK_ATTEMPTS:
                await asyncio.sleep(_READBACK_RETRY_S)
        return observed

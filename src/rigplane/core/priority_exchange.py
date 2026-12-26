"""Cancellation-safe serialization for urgent and ordinary exchanges."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from enum import IntEnum

__all__ = ["ExchangeTier", "PriorityExchangeGate"]


class ExchangeTier(IntEnum):
    """Strict transport admission order for one indivisible exchange."""

    FORCE_RELEASE = 0
    ABORT = 10
    URGENT = 20
    ORDINARY = 30


class PriorityExchangeGate:
    """Serialize one active exchange, preferring urgent queued waiters."""

    def __init__(self) -> None:
        self._active = False
        self._ordinary_blocked: Callable[[], bool] | None = None
        self._waiters: dict[ExchangeTier, deque[asyncio.Future[None]]] = {
            tier: deque() for tier in ExchangeTier
        }

    def set_ordinary_blocker(self, blocked: Callable[[], bool] | None) -> None:
        """Hold ordinary traffic while higher-priority work is being dispatched."""
        self._ordinary_blocked = blocked
        self.wake()

    def wake(self) -> None:
        """Reconsider parked waiters after the ordinary blocker changes state."""
        if not self._active:
            self._release()

    def _blocked(self, tier: ExchangeTier) -> bool:
        return (
            tier is ExchangeTier.ORDINARY
            and self._ordinary_blocked is not None
            and self._ordinary_blocked()
        )

    def should_yield(self, tier: ExchangeTier) -> bool:
        """Recheck priority after an asynchronous preflight, before sending."""
        return self._blocked(tier) or any(
            not waiter.done()
            for higher in ExchangeTier
            if higher < tier
            for waiter in self._waiters[higher]
        )

    async def _admit(self, *, tier: ExchangeTier, retry: bool) -> None:
        queue = self._waiters[tier]
        if not self._active and not queue and not self._blocked(tier):
            self._active = True
            return
        waiter = asyncio.get_running_loop().create_future()
        if retry:
            queue.appendleft(waiter)
        else:
            queue.append(waiter)
        self.wake()
        try:
            await waiter
        except asyncio.CancelledError:
            if not waiter.cancelled():
                self._release()
            elif waiter in queue:
                queue.remove(waiter)
            raise

    def _release(self) -> None:
        for tier in ExchangeTier:
            if self._blocked(tier):
                continue
            queue = self._waiters[tier]
            while queue:
                waiter = queue.popleft()
                if not waiter.done():
                    self._active = True
                    waiter.set_result(None)
                    return
        self._active = False

    @asynccontextmanager
    async def exchange(
        self, *, tier: ExchangeTier = ExchangeTier.ORDINARY, retry: bool = False
    ) -> AsyncIterator[None]:
        """Hold the single exchange slot until the context exits."""

        await self._admit(tier=tier, retry=retry)
        try:
            yield
        finally:
            self._release()

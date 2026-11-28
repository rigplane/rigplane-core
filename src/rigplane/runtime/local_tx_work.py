"""Abort-fenced execution for local transmit-adjacent provider work."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from .managed_tx_fence import TxAbortFence

__all__ = ["LocalTxWorkRunner"]


_T = TypeVar("_T")
CurrencyCheck = Callable[[], bool]
LocalTxWork = Callable[[CurrencyCheck], Awaitable[_T]]


async def _drain(task: asyncio.Task[object]) -> None:
    try:
        await task
    except asyncio.CancelledError:
        pass


class LocalTxWorkRunner:
    """Register one caller-owned operation with an injected abort fence.

    The runner owns no fence, queue, authority, or lifecycle.  It owns and
    drains the provider task for one call while lending it a fence token and
    live currency check.
    """

    def __init__(
        self,
        abort_fence: TxAbortFence,
        *,
        on_start: Callable[[], None] | None = None,
    ) -> None:
        self._abort_fence = abort_fence
        # MOR-4927: the managed authority's keyed-on-binding record; every
        # run is TX-adjacent work Core itself starts (CW text, tuner TUNE).
        self._on_start = on_start

    async def run(self, work: LocalTxWork[_T]) -> _T:
        if self._on_start is not None:
            self._on_start()
        token = self._abort_fence.issue()

        async def invoke() -> _T:
            return await work(lambda: self._abort_fence.is_current(token))

        task = asyncio.create_task(invoke())

        def cancel_and_drain() -> Awaitable[None]:
            if not task.done():
                task.cancel()
            return _drain(task)

        self._abort_fence.register(token, cancel_and_drain)

        try:
            result = await task
            if not self._abort_fence.is_current(token):
                raise asyncio.CancelledError
            return result
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            await _drain(task)
            raise
        finally:
            self._abort_fence.remove(token)

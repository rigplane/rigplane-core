"""Abort-fenced execution for local transmit-adjacent provider work."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NamedTuple, TypeVar

from .controller_authority import received_in_doubt
from .managed_tx_fence import TxAbortFence

__all__ = [
    "LocalTxWorkRunner",
    "ReceivedWork",
    "received_work_is_current",
    "running_received_work",
]


_T = TypeVar("_T")
CurrencyCheck = Callable[[], bool]
LocalTxWork = Callable[[CurrencyCheck], Awaitable[_T]]


#: Whether no forced release came since the frame being executed was received
#: (``ManagedTxAuthority.receive_work``); ``None`` when nobody asked.
received_work_is_current: ContextVar[CurrencyCheck | None] = ContextVar(
    "received_work_is_current", default=None
)


class ReceivedWork(NamedTuple):
    """What is judged when a request arrives, not when it runs."""

    #: For CW text and a tune: whether no forced release came since.
    is_current: CurrencyCheck | None
    #: Whether the link of the controller session that sent it was in doubt.
    in_doubt: bool


@contextmanager
def running_received_work(received: ReceivedWork) -> Iterator[None]:
    """Run with what was judged on arrival.

    Tasks started inside copy it: one that outlives the request must start
    under ``ReceivedWork(None, False)``.
    """
    is_current = received_work_is_current.set(received.is_current)
    in_doubt = received_in_doubt.set(received.in_doubt)
    try:
        yield
    finally:
        received_in_doubt.reset(in_doubt)
        received_work_is_current.reset(is_current)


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
        on_key_start: Callable[[], None] | None = None,
    ) -> None:
        self._abort_fence = abort_fence
        self._on_key_start = on_key_start

    async def run(self, work: LocalTxWork[_T], *, keys_radio: bool = True) -> _T:
        """Run *work* under the fence.

        *keys_radio* is false only for a command known not to put the radio
        on the air: it leaves no transmission of ours behind (MOR-6200).

        Work whose frame was received before a forced release never starts.
        """
        received = received_work_is_current.get()
        if received is not None and not received():
            raise asyncio.CancelledError
        token = self._abort_fence.issue()
        if keys_radio:
            self._abort_fence.unrecorded_tx = True

        async def invoke() -> _T:
            if keys_radio and self._on_key_start is not None:
                self._on_key_start()
            return await work(lambda: self._abort_fence.is_work_current(token))

        task = asyncio.create_task(invoke())

        def cancel_and_drain() -> Awaitable[None]:
            if not task.done():
                task.cancel()
            return _drain(task)

        self._abort_fence.register(token, cancel_and_drain)

        try:
            result = await task
            if not self._abort_fence.is_work_current(token):
                raise asyncio.CancelledError
            return result
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            await _drain(task)
            raise
        finally:
            self._abort_fence.remove(token)

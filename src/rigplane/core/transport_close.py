"""Release barrier shared by managed control transport close paths."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)
_releasing_hooks: ContextVar[tuple[object, ...]] = ContextVar(
    "transport_release", default=()
)


class TransportCloseHook:
    def __init__(
        self, release: Callable[[], Awaitable[None]], *, timeout: float = 5.0
    ) -> None:
        self._release = release
        self._timeout = timeout
        self._pending: asyncio.Task[None] | None = None

    @property
    def in_release_scope(self) -> bool:
        return self._inside.get()

    @contextmanager
    def release_scope(self) -> Iterator[None]:
        token = _releasing_hooks.set((*_releasing_hooks.get(), self))
        try:
            yield
        finally:
            _releasing_hooks.reset(token)

    async def _run(self) -> None:
        with self.release_scope():
            release = asyncio.ensure_future(self._release())
            done, _ = await asyncio.wait((release,), timeout=self._timeout)
            if not done:
                release.cancel()
                release.add_done_callback(self._harvest)
                logger.warning(
                    "Managed TX release timed out before transport close; the rig may still be keyed"
                )
            else:
                try:
                    release.result()
                except (Exception, asyncio.CancelledError):
                    logger.warning(
                        "Managed TX release failed before transport close; the rig may still be keyed",
                        exc_info=True,
                    )

    @staticmethod
    def _harvest(task: asyncio.Future[None]) -> None:
        if not task.cancelled():
            task.exception()

    async def before_close(self) -> None:
        if self in _releasing_hooks.get():
            return
        task = self._pending
        if task is None or task.done():
            task = asyncio.create_task(self._run())
            self._pending = task
        cancelled: asyncio.CancelledError | None = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                if task.cancelled():
                    raise
                cancelled = exc
        task.result()
        if cancelled is not None:
            raise cancelled

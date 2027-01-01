from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from inspect import isawaitable
from typing import Any


Cancellation = Callable[[], Awaitable[None] | None]


@dataclass(frozen=True, slots=True, eq=False)
class TxAbortToken:
    epoch: int
    _fence: object = field(repr=False, compare=False)
    _number: int = field(repr=False, compare=False)
    _work_epoch: int = field(repr=False, compare=False)
    #: What was received and waits for admission (a ``TxKey``), if anything.
    key: Any = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class TxAbortFailure:
    token: TxAbortToken
    error: BaseException


@dataclass(frozen=True, slots=True)
class TxAbortResult:
    epoch: int
    failures: tuple[TxAbortFailure, ...]


class TxAbortFence:
    def __init__(self) -> None:
        self._epoch = 0
        # Moves with every cancellation of CW and tune work, which includes
        # every ``force_off``.
        self._work_epoch = 0
        self._next_number = 0
        self._cancellations: dict[TxAbortToken, tuple[Cancellation, str | None]] = {}
        #: MOR-6200: whether a transmission of ours began that the managed-TX
        #: record does not show (CW text and tune end inside the radio, a
        #: given-up release may not have ended). The next release clears it.
        self.unrecorded_tx = False

    @property
    def epoch(self) -> int:
        return self._epoch

    def issue(self, key: Any = None) -> TxAbortToken:
        token = TxAbortToken(
            self._epoch, self, self._next_number, self._work_epoch, key
        )
        self._next_number += 1
        return token

    def is_current(self, token: TxAbortToken) -> bool:
        return token._fence is self and token.epoch == self._epoch

    def is_work_current(self, token: TxAbortToken) -> bool:
        """:meth:`is_current` for CW and tune work.

        It outlives the registration on purpose: a write handed to the
        transport may still wait there after its operation returned.
        """
        return token._fence is self and token._work_epoch == self._work_epoch

    def register(
        self,
        token: TxAbortToken,
        cancellation: Cancellation,
        *,
        scope: str | None = None,
    ) -> None:
        if scope is not None and type(scope) is not str:
            raise TypeError("scope must be a built-in str or None")
        if not self.is_current(token):
            raise ValueError("cancellation requires a current token")
        if token in self._cancellations:
            raise ValueError("token is already registered")
        self._cancellations[token] = (cancellation, scope)

    def remove(self, token: TxAbortToken) -> bool:
        return self._cancellations.pop(token, None) is not None

    def is_registered(self, token: TxAbortToken) -> bool:
        """Whether ``token`` is neither cancelled nor removed yet."""
        return token in self._cancellations

    def attach(self, token: TxAbortToken, cancellation: Cancellation) -> bool:
        """Give a registered token its cancellation; ``False`` once it is gone."""
        if token not in self._cancellations:
            return False
        self._cancellations[token] = (cancellation, self._cancellations[token][1])
        return True

    def registered(self, scope: str | None) -> tuple[TxAbortToken, ...]:
        """The registered tokens of ``scope``."""
        return tuple(
            token
            for token, (_cancellation, registered) in self._cancellations.items()
            if registered == scope
        )

    def force_off(self) -> Coroutine[Any, Any, TxAbortResult]:
        """Invalidate immediately; await the returned coroutine to finish cleanup."""
        self._epoch += 1
        self._work_epoch += 1
        cancellations = tuple(
            (token, cancellation)
            for token, (cancellation, _scope) in self._cancellations.items()
        )
        self._cancellations.clear()
        return self._cancel(self._epoch, cancellations)

    def cancel_scope(self, scope: str) -> Coroutine[Any, Any, TxAbortResult]:
        if type(scope) is not str:
            raise TypeError("scope must be a built-in str")
        return self.cancel(self.registered(scope))

    def cancel_work(self) -> Coroutine[Any, Any, TxAbortResult]:
        """Cancel the CW and tune work, which has no owner, and nothing else."""
        self._work_epoch += 1
        return self.cancel(self.registered(None))

    def cancel(
        self, tokens: tuple[TxAbortToken, ...]
    ) -> Coroutine[Any, Any, TxAbortResult]:
        """Take ``tokens`` out at once; await the coroutine to finish cleanup."""
        cancellations = tuple(
            (token, self._cancellations.pop(token)[0])
            for token in tokens
            if token in self._cancellations
        )
        return self._cancel(self._epoch, cancellations)

    @staticmethod
    async def _cancel(
        epoch: int, cancellations: tuple[tuple[TxAbortToken, Cancellation], ...]
    ) -> TxAbortResult:
        async def cancel_one(
            token: TxAbortToken, cancellation: Cancellation
        ) -> TxAbortFailure | None:
            try:
                result = cancellation()
                if isawaitable(result):
                    await result
            except BaseException as error:
                return TxAbortFailure(token, error)
            return None

        failures = await asyncio.gather(
            *(cancel_one(token, cancellation) for token, cancellation in cancellations)
        )
        return TxAbortResult(epoch, tuple(failure for failure in failures if failure))

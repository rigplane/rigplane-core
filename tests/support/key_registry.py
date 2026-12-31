"""Key registration for authority fakes, on the real abort fence."""

from __future__ import annotations

from collections.abc import Callable

from rigplane.runtime.managed_tx_authority import TxChannel, TxKey
from rigplane.runtime.managed_tx_fence import TxAbortFence


class KeyRegistry:
    """Key registration as the real authority does it, for fakes."""

    def __init__(self) -> None:
        self.fence = TxAbortFence()

    def receive_key(
        self,
        channel: TxChannel,
        *,
        expires_at_monotonic: float | None = None,
        connection_generation: object | None = None,
    ) -> TxKey:
        key = TxKey(channel, 1, expires_at_monotonic, connection_generation, None)
        key.token = self.fence.issue(key)
        self.fence.register(key.token, lambda: None, scope=channel.owner)
        return key

    def receive_work(self) -> Callable[[], bool]:
        token = self.fence.issue()
        return lambda: self.fence.is_current(token)

    def key_is_registered(self, key: TxKey) -> bool:
        return self.fence.is_registered(key.token)

    def drop_key(self, key: TxKey) -> None:
        self.fence.remove(key.token)

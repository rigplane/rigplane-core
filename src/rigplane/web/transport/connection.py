"""The :class:`Connection` transport protocol.

A structural (PEP 544) protocol describing the minimal full-duplex message
surface the web WebSocket handlers (``control`` / ``scope`` / ``audio``)
depend on. It is intentionally minimal: it declares *only* the methods the
handlers actually call, so any concrete transport that implements these
satisfies it with no edits.

``WebSocketConnection`` (``rigplane.ws``) already exposes exactly
this surface and therefore satisfies ``Connection`` structurally, without any
explicit subclassing or registration. This is a pure typing seam — there is
no behaviour here.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable


@runtime_checkable
class Connection(Protocol):
    """Transport-agnostic full-duplex message connection.

    The surface mirrors ``WebSocketConnection`` exactly for the members the
    handlers use. Signatures (including defaults) match the concrete
    implementation so it structurally satisfies this protocol unchanged.
    """

    async def recv(self) -> tuple[int, bytes]:
        """Receive the next complete message as ``(opcode, payload)``.

        Raises ``EOFError`` on clean close.
        """
        ...

    def on_close(self, notice: Callable[[], None]) -> None:
        """Run ``notice`` once, synchronously, when the transport closes.

        The notice runs where the transport marks itself closed, ahead of
        the ``recv()`` that ends with ``EOFError``: before a WebSocket has
        answered its CLOSE frame, and before a data channel's buffered
        frames are read. What must end with the transport ends there.
        """
        ...

    async def send_text(self, text: str) -> None:
        """Send a text message."""
        ...

    async def send_binary(self, data: bytes) -> None:
        """Send a binary message."""
        ...

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Close the connection with the given status code and reason."""
        ...

    def abort(self) -> None:
        """Immediately tear down the connection without flushing.

        Never blocks (unlike ``close()``, which may await a drain). Used
        as a bounded fallback when a ``close()`` call fails to complete
        promptly (MOR-1429).
        """
        ...

    def is_alive(self) -> bool:
        """True if the connection is open and considered healthy."""
        ...

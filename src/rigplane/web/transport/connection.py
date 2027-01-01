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


@runtime_checkable
class BackpressureSource(Protocol):
    """A connection that reports its unsent send buffer (aiortc exposes it)."""

    def buffered_bytes(self) -> int:
        """Unsent bytes currently buffered by the transport."""
        ...

    def accepted_bytes(self) -> int:
        """All bytes the send buffer ever took.

        Less :meth:`buffered_bytes` it is what has left, in sending order: so a
        sender can tell whether one of its messages is still waiting.
        """
        ...

    def set_buffer_low_watermark(self, value: int) -> None:
        """Ask the transport to mark the drain-resume level (best effort)."""
        ...


@runtime_checkable
class MediaBudget(Protocol):
    """A connection whose transport queues without limit, so the sender must ask.

    Only for frames that may be lost (received audio, spectrum). Text, replies
    and commands are never refused: send them without asking.
    """

    def admits_media(self, size: int, *, after_audio: bool = False) -> bool:
        """False when a droppable frame of ``size`` bytes should be skipped now.

        ``after_audio`` also refuses it while received audio waits (spectrum).
        """
        ...

"""Multi-consumer PCM audio tap registry.

Provides fan-out of raw PCM audio data to multiple analysis consumers
(FFT scope, CW auto-tuner, future analyzers) without requiring each
to independently subscribe to the audio bus.

Thread-safety is NOT required — all calls happen from the single
asyncio relay loop in AudioBroadcaster.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from rigplane.core._optional_deps import _require_numpy

TapChannel = Literal["left", "right"]

__all__ = ["TapChannel", "TapHandle", "TapRegistry"]

logger = logging.getLogger(__name__)

_next_id: int = 0


def _alloc_id() -> int:
    global _next_id
    _next_id += 1
    return _next_id


@dataclass(frozen=True, slots=True)
class TapHandle:
    """Opaque handle returned by :meth:`TapRegistry.register`, used to unregister."""

    _id: int = field(repr=False)
    name: str = ""


def _one_channel(pcm: bytes, channel: TapChannel) -> bytes:
    """One channel of interleaved stereo s16le at full level.

    Whole stereo frames only: two samples of two bytes each.
    """
    _require_numpy()
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2", count=len(pcm) // 4 * 2)
    first = 0 if channel == "left" else 1
    return samples[first::2].tobytes()


class TapRegistry:
    """Multi-consumer PCM audio fan-out registry.

    Registered taps receive a copy of every PCM buffer via :meth:`feed`.
    Exceptions in individual taps are logged and do not propagate to the
    caller or affect other taps.
    """

    __slots__ = ("_taps",)

    def __init__(self) -> None:
        self._taps: dict[
            int, tuple[str, Callable[[bytes], None], bool, TapChannel | None]
        ] = {}

    def register(
        self,
        name: str,
        callback: Callable[[bytes], None],
        *,
        passive: bool = False,
        channel: TapChannel | None = None,
    ) -> TapHandle:
        """Register a named tap. Returns an opaque handle for :meth:`unregister`.

        ``channel`` is the stereo channel the tap reads (MOR-5865): the
        stereo contract is L=MAIN / R=SUB, so a tap that corrects a receiver
        names that receiver's channel. ``None`` (default) hands the tap the
        stream as it comes.
        """
        if channel not in (None, "left", "right"):
            raise ValueError("channel must be 'left', 'right' or None")
        tap_id = _alloc_id()
        self._taps[tap_id] = (name, callback, passive, channel)
        logger.debug(
            "tap-registry: registered '%s' (id=%d, total=%d)",
            name,
            tap_id,
            len(self._taps),
        )
        return TapHandle(_id=tap_id, name=name)

    def unregister(self, handle: TapHandle) -> None:
        """Remove a tap by handle. No-op if already unregistered."""
        removed = self._taps.pop(handle._id, None)
        if removed is not None:
            logger.debug(
                "tap-registry: unregistered '%s' (id=%d, total=%d)",
                removed[0],
                handle._id,
                len(self._taps),
            )

    def feed(self, pcm: bytes, channels: int = 1) -> None:
        """Fan out PCM data to all registered taps.

        On a two-channel (interleaved s16le) stream a tap that named a
        ``channel`` gets that one at full level; a tap that named none gets
        the stream as it comes (the legacy ``set_pcm_tap`` contract). A
        consumer that reads the bytes as mono names its channel (MOR-5865:
        interleaved samples read as mono land every peak at half its
        frequency).

        Exceptions are logged per-tap and do not propagate.
        """
        for tap_id, (name, callback, _passive, channel) in self._taps.items():
            try:
                callback(
                    pcm
                    if channels != 2 or channel is None
                    else _one_channel(pcm, channel)
                )
            except Exception:
                logger.warning(
                    "tap-registry: error in tap '%s' (id=%d)",
                    name,
                    tap_id,
                    exc_info=True,
                )

    @property
    def active(self) -> bool:
        """True if any taps are registered."""
        return len(self._taps) > 0

    @property
    def demand(self) -> bool:
        """True if any non-passive taps are registered."""
        return any(
            not passive for _name, _callback, passive, _channel in self._taps.values()
        )

"""Shared wait for a real RX heartbeat in audio repair tests (MOR-5258).

The first queued RX packet can be PLC concealment filler
(``concealed=True`` from ``_RxPlayoutBuffer._conceal``): subscribers
receive it, but ``AudioBus._on_opus_packet`` never stamps
``last_rx_frame_monotonic`` for it. Tests that read the heartbeat right
after the first ``sub.get`` therefore race filler against ingress.
This helper waits for the delivery event itself. Call it while RX is
healthy — before killing UDP, stopping RX, or suppressing frames —
because after that point no real frame can stamp a fresh heartbeat.
"""

from __future__ import annotations

import math
from typing import Any

from rigplane.audio.session import RX_LIVENESS_TIMEOUT_S
from rigplane.testing.timing import ManualClock, VirtualClock, await_until

_RX_HEARTBEAT_TIMEOUT_S = 10.0


async def await_rx_heartbeat(
    bus: Any,
    *,
    baseline: float | None = None,
    timeout: float = _RX_HEARTBEAT_TIMEOUT_S,
) -> float:
    """Wait for a real (non-concealment) frame to stamp ``bus``.

    With ``baseline``, waits until the stamp advances past it, so a
    stale heartbeat from a spent episode is not accepted when the
    first post-rebuild packet is concealment filler.
    """
    await await_until(
        lambda: (
            bus.last_rx_frame_monotonic is not None
            and (baseline is None or bus.last_rx_frame_monotonic > baseline)
        ),
        timeout=timeout,
        description="a real RX frame stamping the bus heartbeat",
    )
    heartbeat = bus.last_rx_frame_monotonic
    assert heartbeat is not None
    assert baseline is None or heartbeat > baseline
    return heartbeat


def _rx_silence_deadline(start: float) -> float:
    target = start + RX_LIVENESS_TIMEOUT_S
    if target - start < RX_LIVENESS_TIMEOUT_S:
        target = math.nextafter(target, math.inf)
    previous = math.nextafter(target, -math.inf)
    while previous - start >= RX_LIVENESS_TIMEOUT_S:
        target = previous
        previous = math.nextafter(target, -math.inf)
    return target


def advance_rx_silence(clock: ManualClock) -> float:
    """Advance to the first representable time at or beyond the RX threshold."""
    start = clock()
    target = _rx_silence_deadline(start)
    # A single addition can round past target when the spacing changes at a
    # power of two. Advance in two steps so the exact target stays reachable.
    clock.advance((target - start) / 2)
    return clock.advance(target - clock())


async def elapse_rx_silence(clock: VirtualClock, reference: float) -> None:
    """Run timers until the first representable time meeting the threshold."""
    target = _rx_silence_deadline(reference)
    await clock.elapse(max(0.0, (target - clock()) / 2))
    await clock.elapse(max(0.0, target - clock()))

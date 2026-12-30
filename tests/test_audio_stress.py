"""Stress tests for audio pipeline: high-frequency RX with slow consumer, clean teardown.

- Feed many RX audio frames back-to-back on a virtual clock, each callback
  consuming its processing time on the shared clock; assert jitter buffer /
  queue does not grow without bound.
- Run for a bounded duration; assert jitter buffer / queue does not grow without bound.
- After stop_rx(), assert background task is cancelled and no lingering work.
Uses mock transport and controlled frame source; no real hardware.
"""

from __future__ import annotations

import asyncio
import struct
from unittest.mock import AsyncMock

from rigplane.audio import (
    AUDIO_HEADER_SIZE,
    AudioStream,
    AudioState,
)
from rigplane.testing.timing import VirtualClock, await_until, virtual_clock
from rigplane.types import PacketType

# Match test_audio.py
SENDER_ID = 0xAABBCCDD
RECEIVER_ID = 0x11223344


def _make_audio_bytes(
    opus_data: bytes,
    *,
    ident: int = 0x9781,
    send_seq: int = 0,
    sender_id: int = SENDER_ID,
    receiver_id: int = RECEIVER_ID,
    pkt_type: int = PacketType.DATA,
) -> bytes:
    total = AUDIO_HEADER_SIZE + len(opus_data)
    pkt = bytearray(total)
    struct.pack_into("<I", pkt, 0x00, total)
    struct.pack_into("<H", pkt, 0x04, pkt_type)
    struct.pack_into("<H", pkt, 0x06, 0)
    struct.pack_into("<I", pkt, 0x08, sender_id)
    struct.pack_into("<I", pkt, 0x0C, receiver_id)
    struct.pack_into("<H", pkt, 0x10, ident)
    struct.pack_into(">H", pkt, 0x12, send_seq)
    struct.pack_into(">H", pkt, 0x16, len(opus_data))
    pkt[AUDIO_HEADER_SIZE:] = opus_data
    return bytes(pkt)


def _make_audio_packet_queue(count: int) -> list[bytes]:
    """Build `count` raw UDP audio packets (seq 0..count-1)."""
    return [_make_audio_bytes(bytes([i % 256] * 160), send_seq=i) for i in range(count)]


class QueuedAudioTransport:
    """Mock transport that returns queued audio packets from receive_packet, then timeouts."""

    def __init__(self, packets: list[bytes]) -> None:
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        for p in packets:
            self._queue.put_nowait(p)
        self.my_id = SENDER_ID
        self.remote_id = RECEIVER_ID
        self.send_tracked = AsyncMock()

    async def receive_packet(self, timeout: float = 5.0) -> bytes:
        # asyncio.timeout, not wait_for: on 3.11 wait_for can swallow a
        # cancellation, and stop_pump then never returns (MOR-3575).
        async with asyncio.timeout(timeout):
            return await self._queue.get()

    async def connect(self, host: str, port: int) -> None:
        pass

    async def disconnect(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Audio RX stress: high packet rate, slow consumer, jitter buffer bounded
# ---------------------------------------------------------------------------


@virtual_clock
async def test_audio_stress_slow_consumer_jitter_bounded(clock: VirtualClock) -> None:
    """High-frequency RX packets with slow consumer; jitter buffer pending must not grow unbounded."""
    num_packets = 400
    slow_delay_s = 0.02
    run_duration_s = 3.0
    jitter_depth = 5
    # JitterBuffer caps at depth * 4
    max_pending_cap = jitter_depth * 4

    packets = _make_audio_packet_queue(num_packets)
    transport = QueuedAudioTransport(packets)
    stream = AudioStream(transport, jitter_depth=jitter_depth)

    received: list = []
    max_pending_seen = 0
    started_at = clock.now

    def slow_callback(pkt: object) -> None:
        # Model the original 20 ms blocking consumer delay on the shared
        # virtual clock: every delivered packet consumes slow_delay_s of
        # virtual time. A bare advance moves the clock without firing timers,
        # so the drain below stays loop-turn driven while virtual time prices
        # each packet's processing cost. No elapse() may own the window while
        # callbacks advance it (its fixed target would go backwards), so the
        # bounded observation is the drain itself: a 400-deep backlog consumed
        # packet by packet, with pending sampled on every callback under load.
        nonlocal max_pending_seen
        clock.advance(slow_delay_s)
        received.append(pkt)
        stats = stream.get_audio_stats()
        pending = stats.get("jitter_buffer_pending_packets", 0)
        if pending > max_pending_seen:
            max_pending_seen = pending

    await stream.start_rx(slow_callback)
    try:
        # Unpaced polling: delivery needs only loop turns (the backlog is
        # pre-queued, no timer gates it), and ~2 loop passes per packet would
        # take ~8 s of default 10 ms poll sleeps against a 5 s bound.
        # interval=0 pumps loop turns without real-time pacing; the 5 s
        # deadline below stays the bound for a stuck run.
        await await_until(
            lambda: len(received) >= num_packets,
            timeout=5.0,
            interval=0,
            description="all stress packets delivered",
        )
    finally:
        await stream.stop_rx()

    assert clock.now - started_at >= run_duration_s, (
        f"Slow-consumer work under observation too short: "
        f"consumed={clock.now - started_at:.3f}s, bound={run_duration_s:.3f}s"
    )
    assert max_pending_seen <= max_pending_cap, (
        f"Jitter buffer pending grew beyond cap: max_seen={max_pending_seen}, cap={max_pending_cap}"
    )
    assert len(received) >= 1


@virtual_clock
async def test_audio_stress_clean_teardown_no_lingering_tasks(
    clock: VirtualClock,
) -> None:
    """After stop_rx(), RX task is cancelled and no lingering background work."""
    packets = _make_audio_packet_queue(200)
    transport = QueuedAudioTransport(packets)
    stream = AudioStream(transport, jitter_depth=5)

    received: list = []
    await stream.start_rx(lambda pkt: received.append(pkt))

    await await_until(
        lambda: len(received) >= 1,
        timeout=5.0,
        description="first stress packets delivered",
    )
    await stream.stop_rx()
    # Flush any lingering timers or callbacks on the virtual clock instead of
    # waiting them out on the wall clock.
    await clock.elapse(0.2)

    assert stream._rx_task is None
    assert stream.state == AudioState.IDLE

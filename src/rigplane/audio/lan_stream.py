"""Audio streaming for Icom transceivers over LAN (UDP).

Handles RX and TX on the audio UDP port. Payloads use the negotiated codec.
"""

import asyncio
import logging
import struct
from collections import deque
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import combinations, pairwise
from statistics import median
from typing import Callable

from rigplane.core.transport import IcomTransport
from rigplane.core.types import AudioCodec, PacketType
from .media_clock import MediaClock, MediaSpan
from .usb_driver import AudioAlreadyStartedError, AudioNotStartedError

__all__ = [
    "AudioStream",
    "AudioPacket",
    "AudioStats",
    "AudioState",
    "JitterBuffer",
    "AUDIO_HEADER_SIZE",
    "TX_IDENT",
    "RX_IDENT_0xA0",
    "SYNTHETIC_RX_IDENT",
]

logger = logging.getLogger(__name__)

# Audio packet header is 0x18 bytes (standard 0x10 header + 8 audio-specific)
AUDIO_HEADER_SIZE = 0x18

# TX audio ident value
TX_IDENT = 0x0080

#: Maximum audio payload per UDP packet (matches wfview chunking).
#: IC-7610 silently drops packets with larger payloads.
MAX_AUDIO_PAYLOAD = 1364

# RX ident for 0xa0-length frames
RX_IDENT_0xA0 = 0x9781

#: Ident marking locally-framed (synthetic, non-LAN-wire) AudioPackets.
#:
#: USB-codec backends (Icom serial base, Yaesu CAT) capture PCM from the OS
#: audio device — there is no Icom LAN UDP header to parse — and fabricate
#: :class:`AudioPacket` instances to feed the same audio bus as LAN RX.
#: They stamp this ident on every synthetic packet (with a locally counted
#: wrapping uint16 ``send_seq``). The value intentionally equals
#: ``RX_IDENT_0xA0`` so downstream consumers treat synthetic frames exactly
#: like ordinary LAN RX audio (MOR-540).
SYNTHETIC_RX_IDENT = 0x9781


@dataclass(frozen=True, slots=True)
class AudioPacket:
    """Parsed audio packet.

    Attributes:
        ident: Audio stream identifier (0x0080 for TX, varies for RX).
        send_seq: Audio-level sequence number.
        data: Raw audio payload (format depends on negotiated codec —
              PCM16, uLaw, or Opus).  Bytes after Icom LAN header.
        received_at: Monotonic LAN arrival time when tracked by playout.
        concealed: Packet synthesized for a missed deadline.
        span: Position on the source's timeline; ``None`` when the source has
            no known format to count samples in, or no playout to see losses.
    """

    ident: int
    send_seq: int
    data: bytes
    received_at: float | None = field(default=None, compare=False, repr=False)
    concealed: bool = False
    span: MediaSpan | None = field(default=None, compare=False, repr=False)


class AudioState(StrEnum):
    """Audio stream state."""

    IDLE = "idle"
    RECEIVING = "receiving"
    TRANSMITTING = "transmitting"


AudioStatsValue = bool | int | float | str


@dataclass(frozen=True, slots=True)
class AudioStats:
    """Runtime stream statistics snapshot.

    All metrics are JSON-safe primitives and can be serialized directly via
    :meth:`to_dict`.
    """

    active: bool
    state: str
    rx_packets_received: int
    rx_packets_delivered: int
    tx_packets_sent: int
    packets_lost: int
    packet_loss_percent: float
    # EMA of reorder depth, not RFC 3550 jitter.
    reorder_depth_ema_ms: float
    jitter_max_ms: float
    underrun_count: int
    overrun_count: int
    estimated_latency_ms: float
    jitter_buffer_depth_packets: int
    jitter_buffer_pending_packets: int
    duplicates_dropped: int
    stale_packets_dropped: int
    out_of_order_packets: int
    playout_delay_ms: float = 0.0
    playout_target_ms: float = 0.0
    # Buffered in time, past the latency cap when the playout timer ran.
    late_playout_packets_dropped: int = 0

    @classmethod
    def inactive(cls) -> "AudioStats":
        """Build a zeroed, idle stats snapshot."""
        return cls(
            active=False,
            state=AudioState.IDLE,
            rx_packets_received=0,
            rx_packets_delivered=0,
            tx_packets_sent=0,
            packets_lost=0,
            packet_loss_percent=0.0,
            reorder_depth_ema_ms=0.0,
            jitter_max_ms=0.0,
            underrun_count=0,
            overrun_count=0,
            estimated_latency_ms=0.0,
            jitter_buffer_depth_packets=0,
            jitter_buffer_pending_packets=0,
            duplicates_dropped=0,
            stale_packets_dropped=0,
            out_of_order_packets=0,
        )

    def to_dict(self) -> dict[str, AudioStatsValue]:
        """Return a JSON-friendly dictionary representation."""
        return {
            "active": self.active,
            "state": self.state,
            "rx_packets_received": self.rx_packets_received,
            "rx_packets_delivered": self.rx_packets_delivered,
            "tx_packets_sent": self.tx_packets_sent,
            "packets_lost": self.packets_lost,
            "packet_loss_percent": self.packet_loss_percent,
            "reorder_depth_ema_ms": self.reorder_depth_ema_ms,
            "jitter_max_ms": self.jitter_max_ms,
            "underrun_count": self.underrun_count,
            "overrun_count": self.overrun_count,
            "estimated_latency_ms": self.estimated_latency_ms,
            "jitter_buffer_depth_packets": self.jitter_buffer_depth_packets,
            "jitter_buffer_pending_packets": self.jitter_buffer_pending_packets,
            "duplicates_dropped": self.duplicates_dropped,
            "stale_packets_dropped": self.stale_packets_dropped,
            "out_of_order_packets": self.out_of_order_packets,
            "playout_delay_ms": self.playout_delay_ms,
            "playout_target_ms": self.playout_target_ms,
            "late_playout_packets_dropped": self.late_playout_packets_dropped,
        }


class JitterBuffer:
    """Reorder-and-delay buffer for incoming audio packets.

    Collects packets and delivers them in sequence-number order after
    a configurable depth of buffering. Handles out-of-order packets,
    duplicates, and gaps (delivering ``None`` for missing packets).

    Args:
        depth: Number of packets to buffer before delivery (default 5,
               which is ~100 ms at 20 ms/packet).

    Example::

        jb = JitterBuffer(depth=5)
        for pkt in jb.push(audio_packet):
            if pkt is None:
                # gap — insert silence
                ...
            else:
                play(pkt.data)
    """

    def __init__(self, depth: int = 5) -> None:
        if depth < 1:
            raise ValueError(f"Jitter buffer depth must be >= 1, got {depth}")
        self._depth = depth
        self._buffer: dict[int, AudioPacket] = {}
        self._next_seq: int | None = None
        self._max_held = depth * 4  # hard cap to prevent memory leak
        self._duplicates_dropped = 0
        self._stale_packets_dropped = 0
        self._gap_count = 0
        self._underrun_count = 0
        self._overrun_count = 0

    @property
    def depth(self) -> int:
        """Configured buffer depth (number of packets)."""
        return self._depth

    @property
    def pending(self) -> int:
        """Number of packets currently held in the buffer."""
        return len(self._buffer)

    @property
    def duplicate_count(self) -> int:
        """Count of duplicate packets dropped."""
        return self._duplicates_dropped

    @property
    def stale_count(self) -> int:
        """Count of stale/old packets dropped."""
        return self._stale_packets_dropped

    @property
    def gap_count(self) -> int:
        """Count of inferred missing packets (gap placeholders)."""
        return self._gap_count

    @property
    def underrun_count(self) -> int:
        """Count of jitter-buffer underrun events."""
        return self._underrun_count

    @property
    def overrun_count(self) -> int:
        """Count of jitter-buffer overrun events."""
        return self._overrun_count

    def push(self, packet: AudioPacket) -> list[AudioPacket | None]:
        """Insert a packet and return any packets ready for delivery.

        Packets are delivered in order. If a gap is detected (missing
        sequence number), ``None`` is yielded in its place.

        Args:
            packet: Incoming audio packet.

        Returns:
            List of packets (or None for gaps) ready for playback.
            May be empty if more buffering is needed.
        """
        seq = packet.send_seq

        # Initialize on first packet
        if self._next_seq is None:
            self._next_seq = seq

        # Ignore duplicates and very old packets
        if seq in self._buffer:
            self._duplicates_dropped += 1
            return []
        # Detect wrap-around: if seq is far behind _next_seq, it's old
        diff = (seq - self._next_seq) & 0xFFFF
        if diff > 0x8000:
            # seq is behind _next_seq (wrapped), ignore
            self._stale_packets_dropped += 1
            return []

        self._buffer[seq] = packet

        # Overflow protection
        if len(self._buffer) > self._max_held:
            self._overrun_count += 1
            return self._flush_all()

        # Only deliver when we have enough buffered
        if len(self._buffer) < self._depth:
            return []

        return self._deliver()

    def flush(self) -> list[AudioPacket | None]:
        """Flush all buffered packets in order (for stream end).

        Returns:
            Remaining packets in order (None for gaps).
        """
        return self._flush_all()

    def _deliver(self) -> list[AudioPacket | None]:
        """Deliver packets starting from _next_seq.

        Delivers as long as the buffer contains enough packets ahead
        of _next_seq to maintain the jitter depth, or the next expected
        packet is available.
        """
        result: list[AudioPacket | None] = []
        assert self._next_seq is not None

        while self._buffer:
            seq = self._next_seq

            if seq in self._buffer:
                result.append(self._buffer.pop(seq))
                self._next_seq = (seq + 1) & 0xFFFF
            else:
                # seq is missing — is it a gap or should we wait?
                # Count how many packets we hold that are ahead of seq
                ahead_count = sum(
                    1 for s in self._buffer if 0 < ((s - seq) & 0xFFFF) < 0x8000
                )
                if ahead_count >= self._depth:
                    # Enough evidence that seq is lost → gap
                    result.append(None)
                    self._gap_count += 1
                    self._next_seq = (seq + 1) & 0xFFFF
                else:
                    # Not enough buffered ahead, wait for more packets
                    self._underrun_count += 1
                    break

        return result

    def _flush_all(self) -> list[AudioPacket | None]:
        """Flush everything, filling gaps with None."""
        result: list[AudioPacket | None] = []
        if not self._buffer:
            return result

        assert self._next_seq is not None
        max_seq = max(self._buffer)
        # Handle wrap: deliver up to max_seq
        while self._next_seq != ((max_seq + 1) & 0xFFFF):
            seq = self._next_seq
            if seq in self._buffer:
                result.append(self._buffer.pop(seq))
            else:
                result.append(None)
                self._gap_count += 1
            self._next_seq = (self._next_seq + 1) & 0xFFFF
            # Safety: prevent infinite loop
            if len(result) > self._max_held + self._depth:
                break

        self._buffer.clear()
        return result


_RX_MIN_DELAY = 0.120
_RX_MAX_DELAY = 0.600
# Leave a few milliseconds for the event loop to dispatch the timer at the cap.
_RX_DEADLINE_SLACK = 0.005
_RX_HEADROOM = 0.040
# How long past its deadline a number the radio has not sent yet is covered
# with silence before it is given up as lost (MOR-5193).
_RX_LATE_GRACE = 0.040
# The radio sends 20 ms blocks: a later fragment is early by its place in one.
_RX_BLOCK = 0.020
_RX_MAX_FRAGMENTS = 4
_RX_CALM_WINDOW = 30.0
_RX_DECAY_RATE = 0.020
_RX_MAX_DATAGRAMS = 192
_RX_MAX_PAYLOAD_BYTES = 256 * 1024
# Track minima in 125 ms nominal media windows and retain up to 32.
_RX_CADENCE_WINDOW = 0.125
_RX_CADENCE_MAX_SAMPLES = 32
# The legacy fast path requires three consecutive rises of at least 11 ms.
_RX_CADENCE_SAMPLES = 4
_RX_CADENCE_MIN_RISE = 0.011
# The slow path requires both 4 ms/s of phase growth and 40 ms across the span.
_RX_CADENCE_MIN_SLOPE = 0.004
_RX_CADENCE_MIN_DRIFT = 0.040
_CLOCK_EPSILON = 1e-7

_PCM_FRAME_BYTES = {
    AudioCodec.ULAW_1CH: 1,
    AudioCodec.ULAW_2CH: 2,
    AudioCodec.PCM_1CH_8BIT: 1,
    AudioCodec.PCM_2CH_8BIT: 2,
    AudioCodec.PCM_1CH_16BIT: 2,
    AudioCodec.PCM_2CH_16BIT: 4,
}

#: Sample width for the PCM codecs that crossfade (u-law/Opus keep the hard cut).
_PCM_SAMPLE_WIDTH = {
    AudioCodec.PCM_1CH_8BIT: 1,
    AudioCodec.PCM_2CH_8BIT: 1,
    AudioCodec.PCM_1CH_16BIT: 2,
    AudioCodec.PCM_2CH_16BIT: 2,
}


def _cadence_slope(samples: list[tuple[float, float]]) -> float:
    """Estimate phase growth using the Theil–Sen slope of the window minima."""
    return median(
        (phase_j - phase_i) / (at_j - at_i)
        for (at_i, phase_i), (at_j, phase_j) in combinations(samples, 2)
    )


def _opus_timing(data: bytes) -> tuple[float, bytes]:
    """Return the packet duration and an equivalent Opus PLC packet (RFC 6716 §3)."""
    config = data[0] >> 3
    if config >= 16:
        frame_ms = (2.5, 5, 10, 20)[config % 4]
    elif config >= 12:
        frame_ms = (10, 20)[config % 2]
    else:
        frame_ms = (10, 20, 40, 60)[config % 4]
    code = data[0] & 3
    frames = (data[1] & 0x3F if len(data) > 1 else 0) if code == 3 else min(code + 1, 2)
    duration_ms = frame_ms * frames
    if not 0 < duration_ms <= 120:
        return 0.0, b""
    # Zero-byte coded frames request decoder concealment. Use CBR framing
    # so the zero sizes need no length fields.
    toc = data[0] & ~3
    plc = bytes((toc + frames - 1,)) if frames <= 2 else bytes((toc | 3, frames))
    return duration_ms / 1000, plc


@dataclass(frozen=True, slots=True)
class _RxDatagram:
    packet: AudioPacket
    duration: float
    opus_plc: bytes
    reordered: bool


class _RxPlayoutBuffer:
    """Pace RX media and estimate jitter from monotonic packet arrivals."""

    def __init__(
        self, codec: AudioCodec, sample_rate: int, clock: Callable[[], float]
    ) -> None:
        self.clock = clock
        self._frame_bytes = _PCM_FRAME_BYTES.get(codec, 0)
        self._bytes_per_second = self._frame_bytes * sample_rate
        self._sample_rate = sample_rate
        self._positions = MediaClock()
        # ``_media_at`` up to which positions are assigned. It lags behind while
        # slots pass without audio, also those dropped to shorten the delay, and
        # runs ahead while inserted silence is given back.
        self._covered = 0.0
        # The part of ``_lag`` that is delay moved to the clock, not silence.
        self._moved = 0.0
        self._sample_width = _PCM_SAMPLE_WIDTH.get(codec)
        self._silence_byte = (
            b"\xff"
            if codec in (AudioCodec.ULAW_1CH, AudioCodec.ULAW_2CH)
            else b"\x80"
            if codec in (AudioCodec.PCM_1CH_8BIT, AudioCodec.PCM_2CH_8BIT)
            else b"\x00"
        )
        self._block_start: int | None = None
        self._block_durations: list[float] = []
        self._fragment_pattern: tuple[float, ...] = ()
        self._fragment_phase = 0
        # Durations of the last consecutive datagrams of a stream that does not
        # flag the first fragment of a block (G7250, Opus).
        self._run: deque[float] = deque(maxlen=2 * _RX_MAX_FRAGMENTS)
        self._run_next = 0
        # An Opus stream whose received packets once had different durations:
        # a lost packet's length is then unknown for good.
        self._opus_varied = False
        # A lost datagram's duration was only a guess.
        self._gap_unknown = False
        self._buffer: dict[int, _RxDatagram] = {}
        self._payload_bytes = 0
        self._next_seq: int | None = None
        self._media_at = 0.0
        self._committed = False
        self._last_duration = 0.020
        self._last_ident = RX_IDENT_0xA0
        self._opus_plc = b""
        self._silence_elapsed = 0.0
        self._missed: dict[int, float] = {}
        # The newest number the radio has sent (unwrapped like ``_next_seq``).
        self._newest: int | None = None
        # Source timing added to nominal media time, including silence holds
        # for numbers the radio has not sent yet (MOR-5193).
        self._lag = 0.0
        # ``(deadline, lag)`` when the wait for an unsent number began; stays
        # set while the stream is behind the playout clock, ``None`` once a
        # datagram was delivered.
        self._waiting: tuple[float, float] | None = None
        # The radio has been seen sending again, but behind the cursor: the
        # catch-up after a grace expiry overran it (MOR-5193). The cursor
        # then holds under silence until ingress reaches it.
        self._behind = False
        self._resuming = False
        self._cadence_samples: deque[tuple[float, float]] = deque(
            maxlen=_RX_CADENCE_MAX_SAMPLES
        )
        self._cadence_low: tuple[float, float] | None = None
        self._cadence_until = 0.0
        # Extra elapsed source time per second of nominal media.
        self._source_rate_deficit = 0.0
        self._paced_source = False
        # Descending maxima, quantized to milliseconds to bound metadata.
        self._peaks: deque[tuple[float, int]] = deque()
        self._last_excursion = float("-inf")
        self._decay_at = float("-inf")
        self.delay = _RX_MIN_DELAY
        self.duplicate_count = 0
        self.stale_count = 0
        self.gap_count = 0
        self.underrun_count = 0
        self.overrun_count = 0
        self.late_playout_count = 0

    @property
    def depth(self) -> int:
        return round(self.delay / self._last_duration)

    @property
    def pending(self) -> int:
        return len(self._buffer)

    @property
    def deadline(self) -> float | None:
        if self._next_seq is None:
            return None
        if not self._buffer and self._silence_elapsed >= _RX_MAX_DELAY - _CLOCK_EPSILON:
            return None
        return self._media_at + self.delay

    def _observe(
        self, now: float, excursion: float, *, reordered_duration: float | None = None
    ) -> None:
        if (
            self._paced_source
            and reordered_duration is not None
            and excursion <= _RX_MIN_DELAY
        ):
            # The floor covers this reorder. Allow one fragment for phase
            # error in the paced source clock.
            excursion -= max(0.0, _RX_HEADROOM - reordered_duration)
        ms = round(min(excursion, _RX_MAX_DELAY - _RX_HEADROOM) * 1000)
        if ms + round(_RX_HEADROOM * 1000) <= round(_RX_MIN_DELAY * 1000):
            return
        if (ms / 1000 + _RX_HEADROOM) > self.delay - self._last_duration:
            # Only an excursion that needs the present delay restarts the calm
            # window; a smaller one just limits how far the delay may fall.
            self._last_excursion = max(self._last_excursion, now)
        while self._peaks and self._peaks[0][0] <= now - _RX_CALM_WINDOW:
            self._peaks.popleft()
        while self._peaks and self._peaks[-1][1] <= ms:
            self._peaks.pop()
        self._peaks.append((now, ms))

    def _needed(self, now: float) -> float:
        """The delay that covers every excursion inside the calm window."""
        for arrived, ms in self._peaks.copy():
            if arrived > now - _RX_CALM_WINDOW:
                return max(_RX_MIN_DELAY, (ms + round(_RX_HEADROOM * 1000)) / 1000)
        return _RX_MIN_DELAY

    def target(self, now: float) -> float:
        return max(self._needed(now), self.delay - self._decay_budget(now))

    def _decay_budget(self, now: float) -> float:
        calm_since = max(self._last_excursion + _RX_CALM_WINDOW, self._decay_at)
        return max(0.0, now - calm_since) * _RX_DECAY_RATE

    def _source_time(self) -> float:
        if not self._paced_source or len(self._cadence_samples) < _RX_CADENCE_SAMPLES:
            return self._media_at
        media_at = self._media_at - self._lag
        anchor, phase = self._cadence_samples[-1]
        # During a loss burst, stop extrapolating beyond the next window.
        elapsed = min(media_at - anchor, 2 * _RX_CADENCE_WINDOW)
        return media_at + phase + elapsed * self._source_rate_deficit

    def _source_offset(self) -> float:
        """How late even the quickest recent packet is; negative means early."""
        samples = self._cadence_samples
        if self._paced_source or len(samples) < _RX_CADENCE_MAX_SAMPLES:
            return 0.0
        return min(phase for _, phase in samples) - self._lag

    def _absorb_source_offset(self) -> None:
        """Move lateness shared by all recent packets from the delay to the clock.

        The playout deadlines stay where they are (MOR-6520).
        """
        ms = round(min(self.delay - _RX_MIN_DELAY, self._source_offset()) * 1000)
        if ms <= 0:
            return
        self.delay -= ms / 1000
        self._move_to_clock(ms / 1000)
        self._peaks = deque((at, peak - ms) for at, peak in self._peaks)

    def _track_cadence(self, now: float, arrival: float) -> None:
        media_at = self._media_at - self._lag
        phase = arrival - media_at
        low = self._cadence_low
        if low is None:
            self._cadence_low = (media_at, phase)
            self._cadence_until = media_at + _RX_CADENCE_WINDOW
            return
        if media_at < self._cadence_until:
            if phase < low[1]:
                self._cadence_low = (media_at, phase)
            return

        self._cadence_low = (media_at, phase)
        self._cadence_until = media_at + _RX_CADENCE_WINDOW
        samples = self._cadence_samples
        samples.append(low)
        count = len(samples)
        if count < _RX_CADENCE_SAMPLES:
            return
        fast_path = count < 2 * _RX_CADENCE_SAMPLES
        minima = list(samples)
        first_index = -_RX_CADENCE_SAMPLES if fast_path else 0
        first_at, first_phase = minima[first_index]
        last_at, last_phase = minima[-1]
        span = last_at - first_at
        slope = (
            (last_phase - first_phase) / span if fast_path else _cadence_slope(minima)
        )
        self._source_rate_deficit = max(0.0, slope)
        if self._paced_source:
            return
        if fast_path:
            phases = [phase for _, phase in minima[-_RX_CADENCE_SAMPLES:]]
            if any(
                after - before < _RX_CADENCE_MIN_RISE
                for before, after in zip(phases, phases[1:])
            ):
                return
        else:
            if slope < _RX_CADENCE_MIN_SLOPE or slope * span < _RX_CADENCE_MIN_DRIFT:
                return
            midpoint = count // 2
            if (
                _cadence_slope(minima[:midpoint]) < slope / 2
                or _cadence_slope(minima[midpoint:]) < slope / 2
            ):
                return
            # A ramp rises in most windows, while latency steps leave flat minima.
            increments = (
                after - before for (_, before), (_, after) in pairwise(minima)
            )
            if median(increments) < 0.5 * slope * _RX_CADENCE_WINDOW:
                return
        self._paced_source = True
        # The peaks measured on the nominal clock included the drift. Move
        # that part of the startup delay into the source offset, keeping the
        # next playout deadline fixed.
        reclassified = min(
            self.delay - _RX_MIN_DELAY, max(0.0, self._source_time() - self._media_at)
        )
        self.delay -= reclassified
        self._move_to_clock(reclassified)
        self._peaks.clear()
        self._last_excursion = float("-inf")
        self._decay_at = now

    def _guess_duration(self, seq: int) -> float:
        if self._fragment_pattern:
            return self._fragment_pattern[
                (seq - self._fragment_phase) % len(self._fragment_pattern)
            ]
        return self._last_duration

    def _learn_fragments(self, seq: int, ident: int, duration: float) -> None:
        # The first-fragment flag is 0x0100 on the big-endian wire ident
        # (IC-705 and IC-7610 captures); AudioPacket reads the ident as LE.
        if ident & 1:
            if self._block_start is not None and seq - self._block_start == len(
                self._block_durations
            ):
                self._fragment_pattern = tuple(self._block_durations)
                self._fragment_phase = seq
            self._block_start = seq
            self._block_durations.clear()
        if (
            self._block_start is not None
            and seq - self._block_start
            == len(self._block_durations)
            < _RX_MAX_DATAGRAMS
        ):
            self._block_durations.append(duration)

    def _learn_repetition(self, seq: int, duration: float) -> None:
        """Without a flag: take whole blocks whose sizes came twice in a row."""
        if seq != self._run_next:
            self._run.clear()
        self._run.append(duration)
        run = list(self._run)
        if not self._frame_bytes:
            # Opus packets are not fragments: once two received packets of
            # this stream had different durations, the length of a lost
            # packet is unknown for good. Learn no pattern and clear an
            # existing one, so the packet after a loss starts a new
            # generation. PCM keeps its block repetition below.
            if len(set(run)) > 1:
                self._fragment_pattern = ()
                self._opus_varied = True
            if self._opus_varied:
                return
        # Opus packets are not fragments: only a constant length is a layout.
        for count in range(1, (len(run) // 2 if self._frame_bytes else 1) + 1):
            blocks = sum(run[-count:]) / _RX_BLOCK
            whole = abs(blocks - round(blocks)) < 1e-6 or not self._frame_bytes
            if whole and run[-count:] == run[-2 * count : -count]:
                self._fragment_pattern = tuple(run[-count:])
                self._fragment_phase = seq + 1
                return

    def push(self, packet: AudioPacket, now: float) -> None:
        size = len(packet.data)
        plc = b""
        if self._frame_bytes:
            if size % self._frame_bytes:
                return
            duration = size / self._bytes_per_second
        else:
            duration, plc = _opus_timing(packet.data)
            if not duration:
                return

        if self._next_seq is None:
            self._next_seq = packet.send_seq
            self._media_at = self._covered = now
        delta = ((packet.send_seq - self._next_seq + 0x8000) & 0xFFFF) - 0x8000
        seq = self._next_seq + delta
        # Whether the datagram shows the radio further than ever before.
        advanced = self._newest is None or seq > self._newest
        if advanced:
            self._newest = seq
            if self.deadline is None:
                self._resuming = True
                self._cadence_samples.clear()
                self._cadence_low = None
        # Allow the first block's fragments to reorder before we commit to
        # a starting sequence. After that the cursor never moves backward.
        rewind = 0.0
        if -_RX_MAX_DATAGRAMS <= delta < 0 and not self._committed:
            rewind = duration + sum(
                self._guess_duration(missing)
                for missing in range(seq + 1, self._next_seq)
            )
        startup_rewind = rewind > 0 and now - self._media_at + rewind <= self.delay
        if delta < 0 and not startup_rewind:
            self.stale_count += 1
            if advanced:
                # MOR-5193: fresh media, but behind the cursor. The catch-up
                # after a grace expiry steps through numbers the radio has not
                # sent, one per ``_last_duration`` — 5.8 ms after a 556-byte
                # tail fragment, almost twice the radio's cadence — so after a
                # loss burst it is ahead of the radio for good. Only a datagram
                # the radio had never been seen at proves that; a retransmit
                # of an older number is just the existing stale case. Hold the
                # cursor (``pop``) until ingress reaches it.
                self._behind = True
            missed_at = self._missed.pop(seq, None)
            if missed_at is not None and not self._frame_bytes:
                # Its slot was given the length of its neighbours.
                self._gap_unknown |= duration != self._guess_duration(seq)
            if (
                missed_at is not None
                and now - missed_at <= 2 * _RX_MAX_DELAY
                and not (self._paced_source and self._resuming)
            ):
                self._observe(
                    now,
                    now - missed_at,
                    reordered_duration=None if advanced else duration,
                )
            return
        if delta >= _RX_MAX_DATAGRAMS and advanced and self.deadline is None:
            # MOR-5193: playout parked after a loss longer than the receive
            # window (concealment budget exhausted, no timer, empty buffer).
            # A fresh forward datagram — not a stale retransmit, which is
            # not ``advanced`` — re-anchors the cursor on itself so paced
            # live packets are buffered again instead of rejected forever
            # by the window check below.
            self._buffer.clear()
            self._payload_bytes = 0
            self._next_seq = seq
            self._restart_media(now)
            self._silence_elapsed = 0.0
            self._cadence_samples.clear()
            self._cadence_low = None
            self._waiting = None
            self._behind = False
            self._missed.clear()
            # Like startup, let the re-anchored block's fragments reorder.
            self._committed = False
            delta = 0
        if seq in self._buffer:
            self.duplicate_count += 1
            return
        if (
            delta >= _RX_MAX_DATAGRAMS
            or self.pending >= _RX_MAX_DATAGRAMS
            or self._payload_bytes + size > _RX_MAX_PAYLOAD_BYTES
        ):
            self.overrun_count += 1
            return
        if startup_rewind:
            self._next_seq = seq
        self._buffer[seq] = _RxDatagram(packet, duration, plc, reordered=not advanced)
        self._payload_bytes += size

    def pop(self, now: float) -> AudioPacket | None:
        deadline = self.deadline
        if deadline is None or deadline > now + _CLOCK_EPSILON:
            return None
        seq = self._next_seq
        assert seq is not None
        datagram = self._buffer.get(seq)
        duration = (
            datagram.duration if datagram is not None else self._guess_duration(seq)
        )
        timely = False
        target = self.delay
        source_at = self._source_time()
        if datagram is not None:
            arrival = datagram.packet.received_at
            assert arrival is not None
            # A parked paced stream may drain a batch with one arrival time.
            # Its old deadlines can expire media, but cannot measure cadence.
            if not (self._paced_source and self._resuming):
                self._track_cadence(now, arrival)
                self._absorb_source_offset()
                source_at = self._source_time()
                self._observe(
                    now,
                    arrival - source_at,
                    reordered_duration=duration if datagram.reordered else None,
                )
            self._behind = False
            timely = arrival <= deadline + _CLOCK_EPSILON
            target = min(self.target(now), _RX_MAX_DELAY - _RX_DEADLINE_SLACK)
            if self._resuming and seq == self._newest and not timely:
                # Keep the old deadlines for the earlier media in a burst.
                # Restart at the newest arrival like a new stream: buffer it for
                # the delay the link needed before the gap. The burst's peaks
                # were measured on the clock this restart replaces (MOR-6520).
                self._restart_media(arrival)
                self._cadence_samples.clear()
                self._cadence_low = None
                self._missed.clear()
                self._peaks.clear()
                self._last_excursion = now
                return None
        # A late event-loop wakeup cannot send a backlog past the hard cap.
        past_cap = now > self._media_at + _RX_MAX_DELAY + _CLOCK_EPSILON
        expired = past_cap or now >= deadline + duration
        if datagram is not None and timely and not expired and target > self.delay:
            self.delay = target
            return None  # Re-prime before releasing any more media.

        if (
            self._paced_source
            and self._waiting is None
            and self._media_at + duration <= source_at + _CLOCK_EPSILON
        ):
            # Fill the source-clock deficit with a whole silence unit while
            # holding the number, even if ingress has already buffered it.
            self._media_at += duration
            self._lag += duration
            self._committed = True
            budget = self._decay_budget(now)
            if (
                budget + _CLOCK_EPSILON >= duration
                and self.delay - self._needed(now) >= duration
            ):
                # Use this silence slot to shorten a grown jitter delay.
                self.delay -= duration
                self._decay_at = now - max(0.0, budget - duration) / _RX_DECAY_RATE
                return None
            if not self._buffer and self._silence_elapsed == 0:
                self.underrun_count += 1
            self._silence_elapsed += duration
            if expired or self._silence_elapsed > _RX_MAX_DELAY + _CLOCK_EPSILON:
                return None
            return self._conceal(seq, duration)

        missed_at = source_at
        if datagram is not None:
            self._buffer.pop(seq)
            self._payload_bytes -= len(datagram.packet.data)
            self._waiting = None
        else:
            # The radio has not been seen past this number yet (``seq >= _newest``).
            unsent = self._newest is None or seq >= self._newest
            if unsent and self._waiting is None:
                self._waiting = (deadline, self._lag)
            waiting = self._waiting
            if (
                unsent
                and waiting is not None
                and (now < waiting[0] + _RX_LATE_GRACE or self._behind)
            ):
                # MOR-5193: the number is not lost yet — the stream is merely
                # behind the playout clock (a radio sending slower than its
                # nominal rate, a block a few milliseconds late once the delay
                # sits at its cap). Cover the wait with silence but keep the
                # cursor on the number, so the datagram is buffered, not
                # stale, when it arrives. Moving on would step the cursor by
                # one number per silence unit — faster than the radio sends —
                # and every later datagram would then be behind the cursor
                # for good. Once the radio has been seen behind the cursor
                # (``_behind``) the same hold has no time limit, up to the
                # concealment budget: a loss burst longer than the grace
                # otherwise let the catch-up overrun the radio the same way.
                self._media_at += duration
                self._lag += duration
                self._committed = True
                if self._behind:
                    # Unlike the grace, this time is not pre-paying skipped
                    # media: it is lag the radio still owes and is kept.
                    waiting = self._waiting = (waiting[0], self._lag)
                if not self._buffer and self._silence_elapsed == 0:
                    self.underrun_count += 1
                self._silence_elapsed += duration
                if expired or self._silence_elapsed > _RX_MAX_DELAY + _CLOCK_EPSILON:
                    # A late wakeup skips the overdue units instead of
                    # emitting them in a burst; the cursor hold stays.
                    return None
                return self._conceal(seq, duration)
            # Not held: the radio moved past the number, or the grace is over
            # and the radio has not been seen behind the cursor.
            self._behind = False
            if waiting is not None and self._lag > waiting[1]:
                # Overdue, or the radio moved past the number: the wait is
                # over. Give its inserted time back (once) so the catch-up
                # below skips exactly the media the silence replaced.
                self._media_at -= self._lag - waiting[1]
                self._lag = waiting[1]
                expired = True
                missed_at = self._source_time()

        self._next_seq = seq + 1
        self._media_at += duration
        self._committed = True
        # Ingress can beat a late timer callback after the nominal deadline.
        # If the slot is still playable, release the real audio in that slot.
        if datagram is not None and (timely or not expired):
            self._last_duration = duration
            self._last_ident = datagram.packet.ident
            self._opus_plc = datagram.opus_plc
            if self._fragment_pattern and self._guess_duration(seq) != duration:
                # The layout changed. If datagrams before this one were lost,
                # the length they were given was the old layout's.
                self._gap_unknown |= seq != self._run_next
                if self._block_start is None:
                    self._fragment_pattern = ()
            if self._frame_bytes:
                self._learn_fragments(seq, datagram.packet.ident, duration)
            if self._block_start is None:
                self._learn_repetition(seq, duration)
            self._run_next = seq + 1
            self._silence_elapsed = 0.0
            if not expired:
                self._resuming = False
            shrunk = self._shrink(now, datagram, seq + 1)
            # MOR-6504: a late wakeup plays the media it already held, in
            # order, until the cursor is back on its deadlines.
            if past_cap:
                self.late_playout_count += 1
            if shrunk or past_cap:
                return None
            return self._stamp(datagram.packet, duration)

        self.gap_count += 1
        if datagram is not None:
            self.stale_count += 1
        else:
            self._gap_unknown |= not self._fragment_pattern
            self._missed[seq] = missed_at
            if len(self._missed) > _RX_MAX_DATAGRAMS:
                self._missed.pop(next(iter(self._missed)))
        if not self._buffer and self._silence_elapsed == 0:
            self.underrun_count += 1
        self._silence_elapsed += duration
        if expired or self._silence_elapsed > _RX_MAX_DELAY + _CLOCK_EPSILON:
            return None

        return self._conceal(seq, duration)

    def _conceal(self, seq: int, duration: float) -> AudioPacket | None:
        """One silence (or codec PLC) unit standing in for ``seq``."""
        payload = self._opus_plc
        if self._frame_bytes:
            samples = round(duration * self._bytes_per_second / self._frame_bytes)
            payload = self._silence_byte * (samples * self._frame_bytes)
        if not payload:
            return None
        return self._stamp(
            AudioPacket(self._last_ident, seq & 0xFFFF, payload, concealed=True),
            duration,
        )

    def _stamp(self, packet: AudioPacket, duration: float) -> AudioPacket:
        """Position the packet emitted for the slot that ``_media_at`` just passed."""
        starts_at = self._media_at - duration
        if not self._frame_bytes:
            duration = _opus_timing(packet.data)[0]  # a PLC packet may differ
        samples = round(duration * self._sample_rate)
        if self._gap_unknown and not packet.concealed:
            self._gap_unknown = False
            self._covered = starts_at
            self._positions.restart()
        passed = round((starts_at - self._covered) * self._sample_rate)
        if passed > 0:
            self._positions.skip(passed)
        elif packet.concealed:
            # Silence comes in whole units, so the unit before this one can
            # reach into its slot. Received audio is never shortened.
            samples = max(0, samples + passed)
        self._covered = max(self._covered, starts_at) + samples / self._sample_rate
        return replace(packet, span=self._positions.take(samples))

    def _move_to_clock(self, delay: float) -> None:
        """Count part of the delay as lag; no media passes, no deadline moves."""
        self._media_at += delay
        self._lag += delay
        self._covered += delay
        self._moved += delay

    def _repay(self, lag: float) -> None:
        """Take lag back from the clock.

        Lag from inserted silence already has positions, so the media dropped or
        lost next is not a gap. Lag moved from the delay never had any.
        """
        moved = max(0.0, lag - max(0.0, self._lag - self._moved))
        self._media_at -= lag
        self._lag -= lag
        self._covered -= moved
        self._moved -= moved

    def _restart_media(self, at: float) -> None:
        """Re-anchor after a pause of unknown length."""
        self._media_at = self._covered = at
        self._lag = self._moved = 0.0
        self._gap_unknown = False
        self._positions.restart()

    def _shrink(self, now: float, datagram: _RxDatagram, next_seq: int) -> bool:
        """Spend calm-time budget on whole media units while the successor is ready."""
        if self._paced_source and self._source_rate_deficit > _CLOCK_EPSILON:
            return False  # The source deficit provides silence slots for decay.
        duration = datagram.duration
        # Media that waits longer than the delay even in the latest packets can
        # be consumed during calm playout.
        repayable_lag = max(0.0, -self._source_offset() - _RX_BLOCK)
        needed = min(self.delay, self._needed(now))
        reduction = self.delay - needed + repayable_lag
        if reduction <= _CLOCK_EPSILON:
            # Calm time spent at the needed delay must not pay for a sudden
            # drop when the excursion that needed it leaves the window.
            self._decay_at = now
            return False
        budget = self._decay_budget(now)
        successor = self._buffer.get(next_seq)
        if successor is None or budget + _CLOCK_EPSILON < min(duration, reduction):
            return False
        if reduction < duration:
            self._repay(repayable_lag)
            self.delay = needed
            return False
        if self._frame_bytes:
            data = datagram.packet.data
            next_data = successor.packet.data
            if next_data.count(self._silence_byte) == len(next_data) and data.count(
                self._silence_byte
            ) != len(data):
                return False
        self._crossfade_successor(datagram.packet.data, next_seq)
        repaid = min(duration, repayable_lag)
        self._repay(repaid)
        self.delay -= duration - repaid
        self._decay_at = now - max(0.0, budget - duration) / _RX_DECAY_RATE
        return True

    def _crossfade_successor(self, dropped: bytes, next_seq: int) -> None:
        """Fade the successor head from the dropped head (~3 ms, PCM only)."""
        successor = self._buffer.get(next_seq) if self._sample_width else None
        if successor is None:
            return  # u-law and Opus keep the hard cut
        width = self._sample_width or 1
        data = successor.packet.data
        rate = self._bytes_per_second // self._frame_bytes
        frames = min(
            round(rate * 0.003),
            len(dropped) // self._frame_bytes,
            len(data) // self._frame_bytes,
        )
        if frames <= 0:
            return
        channels = self._frame_bytes // width
        head = bytearray()
        for frame in range(frames):
            weight = frame / max(1, frames - 1)
            for channel in range(channels):
                offset = (frame * channels + channel) * width
                if width == 2:
                    old = int.from_bytes(
                        dropped[offset : offset + 2], "little", signed=True
                    )
                    new = int.from_bytes(
                        data[offset : offset + 2], "little", signed=True
                    )
                    head += round(old + (new - old) * weight).to_bytes(
                        2, "little", signed=True
                    )
                else:
                    head.append(
                        round(
                            dropped[offset] + (data[offset] - dropped[offset]) * weight
                        )
                    )
        self._buffer[next_seq] = replace(
            successor,
            packet=replace(successor.packet, data=bytes(head) + data[len(head) :]),
        )


class AudioStream:
    """Manages audio RX/TX on the Icom audio UDP port.

    Uses an :class:`IcomTransport` for the underlying UDP communication
    (discovery, pings, retransmit). Audio-specific packet framing is
    handled here.

    Args:
        transport: Connected IcomTransport for the audio port.
        rx_codec: Negotiated RX codec for time-based LAN playout.
        rx_sample_rate: Negotiated RX sample rate in Hz.

    Example::

        stream = AudioStream(audio_transport)
        await stream.start_rx(my_callback)
        # ... later
        await stream.stop_rx()
    """

    def __init__(
        self,
        transport: IcomTransport,
        jitter_depth: int = 5,
        *,
        rx_codec: AudioCodec | None = None,
        rx_sample_rate: int = 48000,
    ) -> None:
        if rx_codec is not None and rx_sample_rate <= 0:
            raise ValueError("RX sample rate must be positive")
        self._transport = transport
        self._state: AudioState = AudioState.IDLE
        self._rx_callback: Callable[[AudioPacket | None], None] | None = None
        self._rx_taps: list[Callable[[AudioPacket | None], None]] = []
        self._rx_task: asyncio.Task[None] | None = None
        self._tx_seq: int = 0
        self._jitter_depth = jitter_depth
        self._rx_codec = rx_codec
        self._rx_sample_rate = rx_sample_rate
        self._jitter_buffer: JitterBuffer | _RxPlayoutBuffer | None = None
        self._playout_timer: asyncio.TimerHandle | None = None
        self._packet_duration_ms = 20.0
        self._rx_packets_received = 0
        self._rx_packets_delivered = 0
        self._rx_packets_lost = 0
        self._tx_packets_sent = 0
        self._last_tx_frame_monotonic: float | None = None
        self._rx_jitter_ema_packets = 0.0
        self._rx_jitter_max_packets = 0
        self._rx_underruns = 0
        self._rx_overruns = 0
        self._rx_duplicates_dropped = 0
        self._rx_stale_packets_dropped = 0
        self._rx_late_playout_dropped = 0
        self._rx_out_of_order_packets = 0
        self._rx_last_seq: int | None = None

    def _reset_rx_stats(self) -> None:
        self._rx_packets_received = 0
        self._rx_packets_delivered = 0
        self._rx_packets_lost = 0
        self._rx_jitter_ema_packets = 0.0
        self._rx_jitter_max_packets = 0
        self._rx_underruns = 0
        self._rx_overruns = 0
        self._rx_duplicates_dropped = 0
        self._rx_stale_packets_dropped = 0
        self._rx_late_playout_dropped = 0
        self._rx_out_of_order_packets = 0
        self._rx_last_seq = None

    @property
    def state(self) -> AudioState:
        """Current audio stream state."""
        return self._state

    @property
    def transport(self) -> IcomTransport:
        """Underlying transport."""
        return self._transport

    def _update_rx_order_stats(self, send_seq: int) -> None:
        if self._rx_last_seq is None:
            self._rx_last_seq = send_seq
            return

        step = (send_seq - self._rx_last_seq) & 0xFFFF
        if step == 0:
            return

        if step < 0x8000:
            deviation = abs(step - 1)
            self._rx_jitter_ema_packets = (
                self._rx_jitter_ema_packets * 0.875 + deviation * 0.125
            )
            if deviation > self._rx_jitter_max_packets:
                self._rx_jitter_max_packets = deviation
            if step != 1:
                self._rx_out_of_order_packets += 1
            if self._jitter_buffer is None and step > 1:
                self._rx_packets_lost += step - 1
                self._rx_underruns += step - 1
            self._rx_last_seq = send_seq
            return

        # Packet appears behind the last seen sequence (likely stale/reordered).
        self._rx_out_of_order_packets += 1

    def _sync_jitter_stats(self) -> None:
        if self._jitter_buffer is None:
            return
        self._rx_packets_lost = self._jitter_buffer.gap_count
        self._rx_underruns = self._jitter_buffer.underrun_count
        self._rx_overruns = self._jitter_buffer.overrun_count
        self._rx_duplicates_dropped = self._jitter_buffer.duplicate_count
        self._rx_stale_packets_dropped = self._jitter_buffer.stale_count
        if isinstance(self._jitter_buffer, _RxPlayoutBuffer):
            self._rx_late_playout_dropped = self._jitter_buffer.late_playout_count

    def _build_audio_stats(self) -> AudioStats:
        self._sync_jitter_stats()
        buffer = self._jitter_buffer
        depth = buffer.depth if buffer is not None else 0
        pending = buffer.pending if buffer is not None else 0
        expected_rx = self._rx_packets_delivered + self._rx_packets_lost
        packet_loss_percent = (
            (self._rx_packets_lost / expected_rx) * 100.0 if expected_rx > 0 else 0.0
        )
        estimated_latency_ms = (
            float(max(depth, pending) * self._packet_duration_ms) if depth > 0 else 0.0
        )
        playout_delay_ms = playout_target_ms = 0.0
        if isinstance(buffer, _RxPlayoutBuffer):
            playout_delay_ms = round(buffer.delay * 1000, 3)
            playout_target_ms = round(buffer.target(buffer.clock()) * 1000, 3)
            estimated_latency_ms = playout_delay_ms

        return AudioStats(
            active=self._state != AudioState.IDLE,
            state=self._state,
            rx_packets_received=self._rx_packets_received,
            rx_packets_delivered=self._rx_packets_delivered,
            tx_packets_sent=self._tx_packets_sent,
            packets_lost=self._rx_packets_lost,
            packet_loss_percent=packet_loss_percent,
            reorder_depth_ema_ms=self._rx_jitter_ema_packets * self._packet_duration_ms,
            jitter_max_ms=self._rx_jitter_max_packets * self._packet_duration_ms,
            underrun_count=self._rx_underruns,
            overrun_count=self._rx_overruns,
            estimated_latency_ms=estimated_latency_ms,
            jitter_buffer_depth_packets=depth,
            jitter_buffer_pending_packets=pending,
            duplicates_dropped=self._rx_duplicates_dropped,
            stale_packets_dropped=self._rx_stale_packets_dropped,
            out_of_order_packets=self._rx_out_of_order_packets,
            playout_delay_ms=playout_delay_ms,
            playout_target_ms=playout_target_ms,
            late_playout_packets_dropped=self._rx_late_playout_dropped,
        )

    def get_audio_stats(self) -> dict[str, AudioStatsValue]:
        """Return runtime audio stats for the current stream.

        Metrics and units:

        - ``rx_packets_received`` / ``rx_packets_delivered`` / ``tx_packets_sent``:
          packet counters (>= 0).
        - ``packets_lost``: inferred missing RX packets (>= 0).
        - ``packet_loss_percent``: percentage in [0.0, 100.0].
        - ``reorder_depth_ema_ms`` / ``jitter_max_ms``: reorder-depth EMA and peak
          deviation estimates in ms (>= 0.0). Despite the legacy ``jitter_max_ms``
          name, both are reorder-depth metrics, not RFC 3550 jitter.
        - ``underrun_count`` / ``overrun_count``: jitter-buffer event counters (>= 0).
        - ``estimated_latency_ms``: current buffering latency estimate in ms (>= 0.0).
        - ``playout_delay_ms`` / ``playout_target_ms``: applied and requested
          LAN RX playout delay in ms (0 when adaptive playout is inactive).
        - ``late_playout_packets_dropped``: packets that were buffered in time but
          past the playout latency cap when the timer ran (>= 0). They are not
          part of ``packets_lost`` or ``stale_packets_dropped``.
        - ``jitter_buffer_depth_packets`` / ``jitter_buffer_pending_packets``:
          packet counts (>= 0).
        """
        return self._build_audio_stats().to_dict()

    # ------------------------------------------------------------------
    # RX
    # ------------------------------------------------------------------

    def add_rx_tap(self, callback: Callable[["AudioPacket | None"], None]) -> None:
        """Add an additional RX listener (tap) that receives all audio packets."""
        if callback not in self._rx_taps:
            self._rx_taps.append(callback)

    def remove_rx_tap(self, callback: Callable[["AudioPacket | None"], None]) -> None:
        """Remove an RX tap."""
        try:
            self._rx_taps.remove(callback)
        except ValueError:
            pass

    async def start_rx(
        self,
        callback: Callable[[AudioPacket | None], None],
        *,
        jitter_depth: int | None = None,
    ) -> None:
        """Start receiving audio from the radio.

        Args:
            callback: Called with each decoded :class:`AudioPacket`.
                When jitter buffering is enabled, ``None`` may be passed
                for gap placeholders (missing packets).
            jitter_depth: 0 bypasses buffering. A positive value enables
                adaptive playout with a negotiated format or sets the
                reorder depth for callers without one.

        Raises:
            AudioAlreadyStartedError: If already receiving or transmitting.
        """
        if self._state != AudioState.IDLE:
            raise AudioAlreadyStartedError(f"Cannot start RX in state {self._state}")

        depth = jitter_depth if jitter_depth is not None else self._jitter_depth
        self._reset_rx_stats()
        if depth > 0 and self._rx_codec is not None:
            self._jitter_buffer = _RxPlayoutBuffer(
                self._rx_codec, self._rx_sample_rate, asyncio.get_running_loop().time
            )
            self._transport.discard_pending_audio()
            self._transport.set_audio_rx_callback(self._on_rx_datagram)
        else:
            self._jitter_buffer = JitterBuffer(depth) if depth > 0 else None
        self._rx_callback = callback
        self._state = AudioState.RECEIVING
        self._rx_task = asyncio.create_task(self._rx_loop())
        logger.info("Audio RX started (jitter_depth=%d)", depth)

    async def stop_rx(self) -> None:
        """Stop receiving audio and drop the packets still held for reordering.

        Held packets arrived before the stop, often before a silent death
        of the leg; handing them to the callback now would stamp a fresh RX
        heartbeat and replay stale audio into the subscriber queues
        (MOR-4214). The next ``start_rx`` begins with a new jitter buffer.
        """
        task = self._rx_task
        if task is None or self._rx_callback is None:
            return
        if self._state == AudioState.RECEIVING:
            self._state = AudioState.IDLE
        if isinstance(self._jitter_buffer, _RxPlayoutBuffer):
            self._transport.set_audio_rx_callback(None)
        if self._playout_timer is not None:
            self._playout_timer.cancel()
            self._playout_timer = None
        self._sync_jitter_stats()
        self._jitter_buffer = None
        self._rx_callback = None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
        finally:
            if self._rx_task is task:
                self._rx_task = None
        logger.info("Audio RX stopped")

    def _deliver_rx(self, packet: AudioPacket | None) -> None:
        if packet is not None and not packet.concealed:
            self._rx_packets_delivered += 1
        if self._rx_callback is not None:
            self._rx_callback(packet)
        for tap in self._rx_taps:
            tap(packet)

    def _on_rx_datagram(self, data: bytes) -> None:
        buffer = self._jitter_buffer
        if not isinstance(buffer, _RxPlayoutBuffer):
            return
        pkt = parse_audio_packet(data)
        if pkt is None:
            return
        now = buffer.clock()
        self._rx_packets_received += 1
        self._update_rx_order_stats(pkt.send_seq)
        buffer.push(
            AudioPacket(pkt.ident, pkt.send_seq, pkt.data, received_at=now), now
        )
        self._schedule_playout(buffer)

    def _schedule_playout(self, buffer: _RxPlayoutBuffer) -> None:
        deadline = buffer.deadline
        if deadline is None:
            return
        if self._playout_timer is not None:
            if self._playout_timer.when() == deadline:
                return
            self._playout_timer.cancel()
        self._playout_timer = asyncio.get_running_loop().call_at(
            deadline, self._playout, buffer
        )

    def _playout(self, buffer: _RxPlayoutBuffer) -> None:
        self._playout_timer = None
        deadline = buffer.deadline
        if deadline is None:
            return
        try:
            # asyncio may dispatch a timer up to one clock tick early.
            packet = buffer.pop(max(deadline, buffer.clock()))
            if packet is not None:
                self._deliver_rx(packet)
        finally:
            self._schedule_playout(buffer)

    async def _rx_loop(self) -> None:
        """Background loop that reads audio packets from transport."""
        while self._state in (AudioState.RECEIVING, AudioState.TRANSMITTING):
            try:
                data = await self._transport.receive_packet(timeout=1.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            if len(data) <= AUDIO_HEADER_SIZE:
                continue  # Control/ping packet, not audio

            pkt = parse_audio_packet(data)
            if pkt is not None and (self._rx_callback is not None or self._rx_taps):
                self._rx_packets_received += 1
                self._update_rx_order_stats(pkt.send_seq)
                if isinstance(self._jitter_buffer, JitterBuffer):
                    for ready in self._jitter_buffer.push(pkt):
                        self._deliver_rx(ready)
                    self._sync_jitter_stats()
                elif self._jitter_buffer is None:
                    self._deliver_rx(pkt)

    # ------------------------------------------------------------------
    # TX
    # ------------------------------------------------------------------

    async def start_tx(self) -> None:
        """Start transmitting audio to the radio.

        Can be called while already receiving (full-duplex).

        The packet numbers go on from the previous transmission: the radio's
        session does, and the Xiegu G7250 plays nothing for a number it has
        already seen (LIVE 2026-12-24, MOR-6522).

        Raises:
            AudioAlreadyStartedError: If already transmitting.
        """
        if self._state == AudioState.TRANSMITTING:
            raise AudioAlreadyStartedError("Already transmitting")
        self._state = AudioState.TRANSMITTING
        self._tx_packets_sent = 0
        self._last_tx_frame_monotonic = None
        logger.info("Audio TX started")

    @property
    def last_tx_frame_monotonic(self) -> float | None:
        return self._last_tx_frame_monotonic

    async def push_tx(self, audio_data: bytes) -> None:
        """Send an audio frame to the radio.

        Large payloads (e.g. raw PCM) are automatically chunked to fit the
        IC-7610 maximum audio payload size (1364 bytes per UDP packet),
        matching the wfview chunking behaviour.

        Args:
            audio_data: Payload encoded with the negotiated TX audio codec.

        Raises:
            AudioNotStartedError: If not in transmitting state.
        """
        if self._state != AudioState.TRANSMITTING:
            raise AudioNotStartedError(f"Cannot push TX in state {self._state}")

        data = audio_data
        offset = 0
        while offset < len(data):
            chunk = data[offset : offset + MAX_AUDIO_PAYLOAD]
            pkt = build_audio_packet(
                chunk,
                sender_id=self._transport.my_id,
                receiver_id=self._transport.remote_id,
                send_seq=self._tx_seq,
            )
            await self._transport.send_tracked(pkt)
            self._last_tx_frame_monotonic = asyncio.get_running_loop().time()
            self._tx_seq = (self._tx_seq + 1) & 0xFFFF
            self._tx_packets_sent += 1
            offset += MAX_AUDIO_PAYLOAD

    async def stop_tx(self) -> None:
        """Stop transmitting audio.

        If RX is still active, state reverts to RECEIVING.
        """
        if self._state != AudioState.TRANSMITTING:
            return
        if (
            self._rx_callback is not None
            and self._rx_task is not None
            and not self._rx_task.done()
        ):
            self._state = AudioState.RECEIVING
        else:
            self._state = AudioState.IDLE
        logger.info("Audio TX stopped")


# ------------------------------------------------------------------
# Packet parsing / building (module-level for easy testing)
# ------------------------------------------------------------------


def parse_audio_packet(data: bytes) -> AudioPacket | None:
    """Parse a raw UDP audio packet into an :class:`AudioPacket`.

    Args:
        data: Raw UDP packet bytes (must be > 0x18 bytes).

    Returns:
        Parsed AudioPacket, or None if the packet is too short or
        is a control/retransmit packet (type != DATA).
    """
    if len(data) <= AUDIO_HEADER_SIZE:
        return None

    pkt_type = struct.unpack_from("<H", data, 0x04)[0]
    if pkt_type != PacketType.DATA:
        return None

    ident = struct.unpack_from("<H", data, 0x10)[0]
    send_seq = struct.unpack_from(">H", data, 0x12)[0]
    # datalen at 0x16 is BE, but we use actual remaining bytes
    audio_data = data[AUDIO_HEADER_SIZE:]

    return AudioPacket(ident=ident, send_seq=send_seq, data=audio_data)


def build_audio_packet(
    audio_data: bytes,
    *,
    sender_id: int,
    receiver_id: int,
    send_seq: int,
    ident: int = TX_IDENT,
) -> bytes:
    """Build a raw UDP audio packet from negotiated-codec audio data.

    Args:
        audio_data: Audio payload encoded with the negotiated stream codec.
        sender_id: Our connection ID.
        receiver_id: Radio's connection ID.
        send_seq: Audio-level sequence number.
        ident: Audio ident field (default TX_IDENT=0x0080).

    Returns:
        Complete UDP packet bytes ready to send.
    """
    total_len = AUDIO_HEADER_SIZE + len(audio_data)
    pkt = bytearray(total_len)

    struct.pack_into("<I", pkt, 0x00, total_len)  # len (LE)
    struct.pack_into("<H", pkt, 0x04, PacketType.DATA)  # type (LE)
    # seq at 0x06 left as 0 — transport will fill it
    struct.pack_into("<I", pkt, 0x08, sender_id)  # sentid (LE)
    struct.pack_into("<I", pkt, 0x0C, receiver_id)  # rcvdid (LE)
    struct.pack_into("<H", pkt, 0x10, ident)  # ident (LE)
    struct.pack_into(">H", pkt, 0x12, send_seq)  # sendseq (BE)
    # 0x14: unused (stays 0)
    struct.pack_into(">H", pkt, 0x16, len(audio_data))  # datalen (BE)

    pkt[AUDIO_HEADER_SIZE:] = audio_data
    return bytes(pkt)

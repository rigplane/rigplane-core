"""LAN RX playout driven through the UDP ingress and the virtual event loop."""

import asyncio
import struct
from collections import defaultdict
from unittest import mock

import pytest

from rigplane.audio import (
    AudioPacket,
    AudioState,
    AudioStream,
    build_audio_packet,
    lan_stream,
)
from rigplane.audio.bus import AudioBus
from rigplane.audio.lan_stream import _RX_MIN_DELAY, _RxPlayoutBuffer
from rigplane.audio.session import RX_LIVENESS_TIMEOUT_S
from rigplane.core.transport import IcomTransport, _UdpProtocol
from rigplane.core.types import AudioCodec
from rigplane.runtime import _civ_rx
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import ManualClock, VirtualClock, virtual_clock


class LanAudioFake:
    def __init__(self, clock: VirtualClock) -> None:
        self.clock = clock
        self.transport = IcomTransport()
        self.protocol = _UdpProtocol(self.transport)
        self.output: list[tuple[float, AudioPacket]] = []
        self.stream = AudioStream(
            self.transport, rx_codec=AudioCodec.PCM_2CH_16BIT, rx_sample_rate=48_000
        )

    def send(self, index: int, size: int) -> None:
        payload = (index + 1).to_bytes(4, "little") * (size // 4)
        self.send_payload(index, payload, ident=0x2681 if index % 3 == 0 else 0x2680)

    def send_payload(self, index: int, payload: bytes, *, ident: int = 0x9781) -> None:
        seq = (index + 65530) & 0xFFFF
        raw = bytearray(
            build_audio_packet(
                payload, sender_id=1, receiver_id=2, send_seq=seq, ident=ident
            )
        )
        struct.pack_into("<H", raw, 6, seq)
        self.protocol.datagram_received(
            bytes(raw),
            ("192.0.2.1", 50003),
        )

    def send_unflagged(self, index: int, size: int) -> None:
        """One datagram of the G7250 mono PCM16 capture: no first-fragment flag."""
        payload = (index + 1).to_bytes(4, "little") * (size // 4)
        self.send_payload(index, payload, ident=0x0080)

    def record(self, packet: AudioPacket | None) -> None:
        assert packet is not None
        self.output.append((self.clock.now, packet))

    async def feed(
        self,
        seconds: int,
        *,
        holds: tuple[tuple[float, float], ...] = (),
        loss: frozenset[int] = frozenset(),
    ) -> None:
        arrivals: dict[float, list[tuple[int, int]]] = defaultdict(list)
        for block in range(seconds * 50):
            sent = block / 50
            arrival = next(
                (
                    start + length
                    for start, length in holds
                    if start <= sent < start + length
                ),
                sent,
            )
            indexes = (3 * block, 3 * block + 1, 3 * block + 2)
            # Reorder the fragments, including at startup and through sequence wrap.
            for index, size in zip(indexes[1:] + indexes[:1], (1364, 1112, 1364)):
                if index not in loss:
                    arrivals[arrival].append((index, size))
            if block % 19 == 0 and indexes[2] not in loss:
                arrivals[arrival].append((indexes[2], 1112))
        for arrival, packets in sorted(arrivals.items()):
            await self.clock.elapse(arrival - self.clock.now)
            for index, size in packets:
                self.send(index, size)
        # Play the last real media without counting the stream-end silence.
        await self.clock.elapse(seconds + 0.61 - self.clock.now)


def media_index(packet: AudioPacket) -> int:
    return int.from_bytes(packet.data[:4], "little") - 1


def test_underrun_does_not_feed_playout_delay_back_into_target() -> None:
    clock = ManualClock()
    buffer = _RxPlayoutBuffer(AudioCodec.PCM_1CH_16BIT, 48_000, clock)
    buffer.push(AudioPacket(0x0080, 0, b"\x01\x00" * 960, received_at=clock()), clock())
    clock.advance(_RX_MIN_DELAY)
    assert buffer.pop(clock()) is not None
    clock.advance(0.020)
    concealed = buffer.pop(clock())
    assert concealed is not None and concealed.concealed
    assert concealed.send_seq == 1
    assert buffer.underrun_count == 1
    assert buffer.target(clock()) == _RX_MIN_DELAY
    clock.advance(0.005)
    late = AudioPacket(0x0080, 1, b"\x02\x00" * 960, received_at=clock())
    buffer.push(late, clock())
    clock.advance(0.015)
    # The held packet is timely at this deadline. Its arrival raises the
    # target to 105 ms of excursion plus 40 ms of headroom, so pop re-primes.
    assert buffer.pop(clock()) is None
    assert buffer.delay == pytest.approx(0.145)
    deadline = buffer.deadline
    assert deadline == pytest.approx(0.185)
    assert deadline is not None
    clock.advance(deadline - clock())
    assert buffer.pop(clock()) == late


@pytest.mark.parametrize("late", [0.008, 0.030, 0.510])
@virtual_clock
async def test_held_packets_dropped_by_a_late_wakeup_are_counted(
    clock: VirtualClock, late: float
) -> None:
    """MOR-6504: a packet that arrived in time is delivered or counted."""
    fake = LanAudioFake(clock)
    radio = IcomRadio("192.0.2.1", model="IC-7610")
    radio._audio_stream = fake.stream
    bus = radio.audio_bus
    await fake.stream.start_rx(fake.record)
    try:
        for index in range(18):  # 120 ms of media, all before its deadline
            fake.send(index, 1112 if index % 3 == 2 else 1364)
        # The loop is busy past the first deadline: no timer fires meanwhile.
        clock.advance(_RX_MIN_DELAY + late)
        await clock.elapse(1.0)
        delivered = [
            media_index(packet) for _, packet in fake.output if not packet.concealed
        ]
        assert delivered == sorted(set(delivered))
        stats = fake.stream.get_audio_stats()
        dropped = stats["late_playout_packets_dropped"]
        assert dropped == 18 - len(delivered)
        if late > 0.5:  # past the 600 ms latency cap for the oldest packets
            assert dropped >= 5
        assert stats["stale_packets_dropped"] == 0
        assert bus.stats["late_playout_packets_dropped"] == dropped
    finally:
        await fake.stream.stop_rx()
    assert fake.stream.get_audio_stats()["late_playout_packets_dropped"] == dropped


# One datagram of the stream lasts 5.8-7.1 ms.
@pytest.mark.parametrize("late", [0.008, 0.030, 0.200])
@virtual_clock
async def test_late_wakeup_plays_the_held_packets_in_order(
    clock: VirtualClock, late: float
) -> None:
    """MOR-6504: a busy loop costs no held media and adds no lasting delay."""
    fake = LanAudioFake(clock)
    await fake.stream.start_rx(fake.record)
    woke = _RX_MIN_DELAY + late
    sizes = [1112 if index % 3 == 2 else 1364 for index in range(60)]
    try:
        for index, size in enumerate(sizes):  # 400 ms of media
            fake.send(index, size)
        clock.advance(woke)  # the loop runs no timer meanwhile
        await clock.elapse(1.0)
        delivered = [
            (now, media_index(packet))
            for now, packet in fake.output
            if not packet.concealed
        ]
        assert [index for _, index in delivered] == list(range(60))
        deadlines = [
            _RX_MIN_DELAY + sum(sizes[:index]) / 192_000 for index in range(60)
        ]
        # Overdue packets play at the wakeup, the others at their own deadlines.
        assert [now for now, _ in delivered] == pytest.approx(
            [max(woke, deadline) for deadline in deadlines]
        )
        stats = fake.stream.get_audio_stats()
        assert stats["playout_delay_ms"] == 120
        assert stats["late_playout_packets_dropped"] == 0
        assert not any(packet.concealed for _, packet in fake.output[:60])
    finally:
        await fake.stream.stop_rx()


@pytest.mark.parametrize(("payload_size", "limit"), [(1364, 192), (2048, 128)])
@virtual_clock
async def test_lan_playout_memory_budget(
    clock: VirtualClock, payload_size: int, limit: int
) -> None:
    fake = LanAudioFake(clock)
    await fake.stream.start_rx(fake.record)
    try:
        for index in range(200):
            fake.send(index, payload_size)
        stats = fake.stream.get_audio_stats()
        assert stats["jitter_buffer_pending_packets"] == limit
        assert stats["overrun_count"] == 200 - limit
        assert fake.transport._packet_queue.empty()
        assert not fake.output
    finally:
        await fake.stream.stop_rx()


@virtual_clock
async def test_lan_opus_uses_toc_duration_and_codec_plc(clock: VirtualClock) -> None:
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(fake.transport, rx_codec=AudioCodec.OPUS_1CH)
    await fake.stream.start_rx(fake.record)
    try:
        fake.send_payload(0, b"\xf8\xff\xfe")  # one 20 ms CELT frame
        await clock.elapse(0.020)
        fake.send_payload(1, b"\xf9\xff\xfe\xff\xfe")  # two 20 ms frames
        await clock.elapse(0.080)  # the next 40 ms packet is lost
        fake.send_payload(3, b"\xf8\xff\xfe")
        await clock.elapse(0.122)
        assert [now for now, _ in fake.output] == pytest.approx(
            [0.120, 0.140, 0.180, 0.220]
        )
        assert [packet.concealed for _, packet in fake.output] == [
            False,
            False,
            True,
            False,
        ]
        assert fake.output[2][1].data == b"\xf9"  # two zero-byte coded frames
    finally:
        await fake.stream.stop_rx()


@pytest.mark.parametrize("spike", [0.1, 0.3, 0.5, 1.0])
@virtual_clock
async def test_periodic_lan_holds(clock: VirtualClock, spike: float) -> None:
    fake = LanAudioFake(clock)
    await fake.stream.start_rx(fake.record)
    try:
        await fake.feed(24, holds=tuple((start, spike) for start in (2, 12, 22)))
        delivered = [
            (now, media_index(packet))
            for now, packet in fake.output
            if not packet.concealed
        ]
        indexes = [index for _, index in delivered]
        assert indexes == sorted(set(indexes))
        assert indexes[:300] == list(range(300))
        if spike == 0.1:
            assert indexes == list(range(24 * 150))
        elif spike < 1:
            assert [index for index in indexes if index >= 12 * 150] == list(
                range(12 * 150, 24 * 150)
            )
        else:
            for start in (2, 12, 22):
                resumed_at, resumed_index = next(
                    (now, index) for now, index in delivered if now >= start + spike
                )
                assert resumed_at - (start + spike) < 1
                assert resumed_index >= (start + spike - 0.6) * 150
                concealed_bytes = sum(
                    len(packet.data)
                    for now, packet in fake.output
                    if start <= now <= resumed_at and packet.concealed
                )
                assert 0 < concealed_bytes / 192_000 <= 0.600001
        offsets = (0.0, 1364 / 192_000, 2728 / 192_000)
        for now, index in delivered:
            source_time = (index // 3) / 50 + offsets[index % 3]
            assert now - source_time <= 0.600001
        stats = fake.stream.get_audio_stats()
        assert stats["duplicates_dropped"] > 0
        expected_delay = min(600, spike * 1000 + 40)
        assert stats["playout_delay_ms"] == pytest.approx(expected_delay, abs=8)
        assert stats["playout_delay_ms"] <= 600
        assert stats["playout_target_ms"] >= 120
    finally:
        await fake.stream.stop_rx()


@pytest.mark.parametrize("spike", [False, True])
@virtual_clock
async def test_calm_lan_playout_returns_to_floor(
    clock: VirtualClock, spike: bool
) -> None:
    fake = LanAudioFake(clock)
    delays: list[float] = []
    targets: list[float] = []
    radio = IcomRadio("192.0.2.1", model="IC-7610")
    radio._audio_stream = fake.stream
    bus = radio.audio_bus

    def record(packet: AudioPacket | None) -> None:
        assert packet is not None
        if not packet.concealed:
            stats = bus.stats
            delays.append(stats["playout_delay_ms"])
            targets.append(stats["playout_target_ms"])

    await fake.stream.start_rx(record)
    try:
        assert bus.stats["playout_delay_ms"] == 120
        await fake.feed(62, holds=((2, 0.5),) if spike else ())
        assert max(delays) > 120 if spike else max(delays) == 120
        assert delays[-1] == 120
        assert targets[-1] == 120
    finally:
        await fake.stream.stop_rx()


@virtual_clock
async def test_loss_and_stop_do_not_replay_or_refresh_heartbeat(
    clock: VirtualClock,
) -> None:
    fake = LanAudioFake(clock)
    radio = IcomRadio("192.0.2.1", model="IC-7610")
    bus = AudioBus(radio, monotonic=clock)
    fake.stream.add_rx_tap(bus._on_opus_packet)
    await fake.stream.start_rx(fake.record)
    try:
        await fake.feed(2, loss=frozenset({16, 108}))
        assert [
            media_index(packet) for _, packet in fake.output if not packet.concealed
        ] == [index for index in range(300) if index not in {16, 108}]
        concealed = [
            (packet.send_seq - 65530) & 0xFFFF
            for _, packet in fake.output
            if packet.concealed
        ]
        assert concealed[:2] == [16, 108]
        assert bus.last_rx_frame_monotonic == pytest.approx(1.98)
        fake.send(16, 1364)
        await clock.elapse(1)
        assert bus.last_rx_frame_monotonic == pytest.approx(1.98)
        assert len([packet for _, packet in fake.output if packet.concealed]) < 100
    finally:
        await fake.stream.stop_rx()


@virtual_clock
async def test_stop_rx_mid_duplex_flushes_the_generation(clock: VirtualClock) -> None:
    fake = LanAudioFake(clock)
    await fake.stream.start_rx(fake.record)
    try:
        fake.send(0, 1364)
        assert fake.stream.get_audio_stats()["jitter_buffer_pending_packets"] == 1
        await fake.stream.start_tx()
        await fake.stream.stop_rx()
        await clock.elapse(1)
        assert fake.output == []
        assert fake.stream.get_audio_stats()["playout_delay_ms"] == 0
        await fake.stream.push_tx(b"pcm")
        await fake.stream.stop_tx()
        await fake.stream.start_rx(fake.record)
        fake.send(0, 1364)
        await clock.elapse(0.121)
        assert [media_index(packet) for _, packet in fake.output] == [0]

        await fake.stream.start_tx()
        await asyncio.gather(fake.stream.stop_rx(), fake.stream.stop_tx())
        assert fake.stream.state is AudioState.IDLE
        await fake.stream.start_rx(fake.record)
    finally:
        await fake.stream.stop_tx()
        await fake.stream.stop_rx()


@virtual_clock(start=1.0)
async def test_rx_burst_preserves_tx_audio_and_ptt_dispatch(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.scope_to(monkeypatch, _civ_rx)

    async def dispatch(adaptive: bool) -> list[tuple[float, str, bytes]]:
        start = clock.now
        fake = LanAudioFake(clock)
        if not adaptive:
            fake.stream = AudioStream(fake.transport)
        radio = IcomRadio("192.0.2.1", model="IC-7610")
        radio._connected = True
        radio._civ_transport = IcomTransport()
        wire: list[tuple[float, str, bytes]] = []
        radio._civ_transport._raw_send = lambda data: wire.append(
            (clock.now - start, "civ", data)
        )
        fake.transport._raw_send = lambda data: wire.append(
            (clock.now - start, "audio", data)
        )
        await fake.stream.start_rx(lambda _: None)
        await fake.stream.start_tx()
        try:
            for index in range(150):
                fake.send(index, 1364)
            await radio.set_ptt(True)
            await fake.stream.push_tx(bytes(1920))
            await clock.elapse(0.25)
            for index in range(150, 250):
                fake.send(index, 1364)
            await radio.set_ptt(False)
            return wire
        finally:
            await fake.stream.stop_tx()
            await fake.stream.stop_rx()
            await radio._civ_runtime.stop_pump()
            radio._connected = False

    baseline = await dispatch(False)
    assert [lane for _, lane, _ in baseline] == ["civ", "audio", "audio", "civ"]
    assert baseline[0][2].endswith(b"\x1c\x00\x01\xfd")
    assert baseline[-1][2].endswith(b"\x1c\x00\x00\xfd")
    assert await dispatch(True) == baseline


_CAP_PREROLL_BLOCKS = 560
_CAP_PREROLL_START = -0.590 - _CAP_PREROLL_BLOCKS * 0.020


async def _playout_cap_preroll(fake: LanAudioFake, *, stereo: bool = False) -> None:
    """Leave a 590 ms arrival excursion on the first scenario block at t=0."""
    fragments = (
        ((1364, 0x2681), (1364, 0x2680), (1112, 0x2680))
        if stereo
        else ((1364, 0x0080), (556, 0x0080))
    )
    # Isolated holds build 575 ms of lead so the first packet after the stall
    # can still reach the cursor and grow the delay to its cap. Between holds
    # the source sends at its nominal rate.
    holds_ms = {
        step * 40: delay for step, delay in enumerate(range(115, 536, 35), start=1)
    }
    arrivals = []
    for block in range(_CAP_PREROLL_BLOCKS):
        arrival = _CAP_PREROLL_START + block * 0.020 + holds_ms.get(block, 0) / 1000
        arrivals.append((arrival, block))
    for arrival, block in sorted(arrivals):
        await fake.clock.elapse(arrival - fake.clock.now)
        preroll_seq_offset = (block - _CAP_PREROLL_BLOCKS) * len(fragments)
        for part, (size, ident) in enumerate(fragments):
            fake.send_payload(
                preroll_seq_offset + part, b"\x01\x00" * (size // 2), ident=ident
            )

    # The last pre-roll block arrives at -610 ms. Start the original stream
    # at zero with its original packet indexes and heartbeat timestamps.
    await fake.clock.elapse(-fake.clock.now)
    fake.output.clear()


# MOR-5687: a slow source is recognised as paced and leaves the cap. The MOR-5193 scenarios below need the
# delay to sit at the cap while blocks arrive late, which can still happen for a slow source the detector does
# not recognise (very noisy arrivals), so they run with recognition switched off. MOR-6520 moves the lateness
# that all recent packets share from the delay to the media clock, so the delay itself reads below the cap.
_slow_source_unrecognised = mock.patch.multiple(
    lan_stream, _RX_CADENCE_MIN_RISE=float("inf"), _RX_CADENCE_MIN_SLOPE=float("inf")
)


@virtual_clock(start=_CAP_PREROLL_START)
@_slow_source_unrecognised
async def test_slow_stream_keeps_delivering_at_the_delay_cap(
    clock: VirtualClock,
) -> None:
    """MOR-5193: a radio sending slower than its nominal sample rate.

    The G7250 capture of 2026-12-02 (``g7250-audio.pcap``, UDP 50003 only):
    8119 RX datagrams in 88.9 s, mono PCM16 pairs of 1364 + 556 bytes (20 ms
    of media) every 21.1-22.7 ms, ident 0x0080 on every packet (no
    first-fragment flag), 12 losses answered by retransmits 2-100 ms later.
    The arrival excursion grows with every block, the playout delay climbs to
    its cap in ~9 s, and from then on each block is a few milliseconds late.
    The conceal step used to move the cursor past such a block (one number
    per 5.8 ms silence unit, twice the radio's cadence), so every later
    datagram was stale and RX went silent until the watchdog reopened the
    port.
    """
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT)
    await fake.stream.start_rx(fake.record)
    blocks = 364  # 8 s at the capture's mean cadence of 22 ms per pair
    try:
        await _playout_cap_preroll(fake)
        for block in range(blocks):
            await clock.elapse(max(0.0, block * 0.022 - clock.now))
            if block == 103:  # the radio resends #200 three pairs later
                fake.send_unflagged(200, 1364)
            for index, size in ((2 * block, 1364), (2 * block + 1, 556)):
                if index != 200:  # lost on the way
                    fake.send_unflagged(index, size)
        await clock.elapse(blocks * 0.022 + 0.7 - clock.now)
        delivered = [
            media_index(packet) for _, packet in fake.output if not packet.concealed
        ]
        # Every datagram but the lost one reaches the callback, in order,
        # including the last two seconds that run at the delay cap.
        assert delivered == [index for index in range(2 * blocks) if index != 200]
        stats = fake.stream.get_audio_stats()
        assert 400 < stats["playout_delay_ms"] <= 595
        assert stats["underrun_count"] > 1
        assert stats["stale_packets_dropped"] == 1  # the late resend of #200
    finally:
        await fake.stream.stop_rx()


@virtual_clock(start=_CAP_PREROLL_START)
async def test_slow_stream_at_a_prior_cap_is_recognised_and_leaves_the_cap(
    clock: VirtualClock,
) -> None:
    """MOR-5687: the G7250-shaped slow stream of the MOR-5193 regression after a cap pre-roll.

    The same scenario as ``test_slow_stream_keeps_delivering_at_the_delay_cap`` with
    recognition left on: the source is recognised as paced, the delay leaves the cap
    for the floor, delivery stays in order and underruns stay bounded.
    """
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT)
    await fake.stream.start_rx(fake.record)
    blocks = 364  # 8 s at the capture's mean cadence of 22 ms per pair
    try:
        await _playout_cap_preroll(fake)
        for block in range(blocks):
            await clock.elapse(max(0.0, block * 0.022 - clock.now))
            if block == 103:  # the radio resends #200 three pairs later
                fake.send_unflagged(200, 1364)
            for index, size in ((2 * block, 1364), (2 * block + 1, 556)):
                if index != 200:  # lost on the way
                    fake.send_unflagged(index, size)
        await clock.elapse(blocks * 0.022 + 0.7 - clock.now)
        delivered = [
            media_index(packet) for _, packet in fake.output if not packet.concealed
        ]
        assert delivered == [index for index in range(2 * blocks) if index != 200]
        stats = fake.stream.get_audio_stats()
        assert stats["playout_delay_ms"] == pytest.approx(120)
        assert stats["playout_target_ms"] == pytest.approx(120)
        assert 1 < stats["underrun_count"] <= 60
        assert stats["stale_packets_dropped"] == 1  # the late resend of #200
    finally:
        await fake.stream.stop_rx()


@virtual_clock
async def test_slow_stream_without_prior_excursion_stays_near_the_delay_floor(
    clock: VirtualClock,
) -> None:
    """A slow source and one retransmit need little playout lead."""
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT)
    await fake.stream.start_rx(fake.record)
    blocks = 364  # 8 s at the capture's mean cadence of 22 ms per pair
    try:
        for block in range(blocks):
            await clock.elapse(max(0.0, block * 0.022 - clock.now))
            if block == 103:  # the radio resends #200 three pairs later
                fake.send_unflagged(200, 1364)
            for index, size in ((2 * block, 1364), (2 * block + 1, 556)):
                if index != 200:  # lost on the way
                    fake.send_unflagged(index, size)
        await clock.elapse(blocks * 0.022 + 0.7 - clock.now)
        delivered = [
            media_index(packet) for _, packet in fake.output if not packet.concealed
        ]
        # The resend is inside the source-relative playout delay.
        assert delivered == list(range(2 * blocks))
        stats = fake.stream.get_audio_stats()
        assert stats["playout_delay_ms"] <= 150
        assert stats["playout_target_ms"] <= 150
        assert stats["stale_packets_dropped"] == 0
    finally:
        await fake.stream.stop_rx()


@virtual_clock(start=_CAP_PREROLL_START)
@_slow_source_unrecognised
async def test_loss_burst_at_the_delay_cap_does_not_wedge_rx(
    clock: VirtualClock,
) -> None:
    """MOR-5193 review: three lost pairs once the delay sits at its cap.

    Same unflagged mono pairs as the slow-stream regression. The delay reaches
    its 595 ms cap at block 279; from block 298 on, every block arrives a few
    milliseconds past its deadline, so the first lost number gets the late
    grace. The grace expires with nothing buffered, and the catch-up used to
    step the cursor through numbers the radio had not sent, one per 5.8 ms
    silence unit. By the time the first surviving pair arrived, about 66 ms
    after that deadline, the cursor was several numbers ahead of it: every
    later datagram was stale, the concealment budget parked the cursor, and
    RX stayed silent while packets kept arriving. Now the cursor holds once
    the radio is seen behind it.
    """
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT)
    bus = AudioBus(IcomRadio("192.0.2.1", model="IC-7610"), monotonic=clock)
    fake.stream.add_rx_tap(bus._on_opus_packet)
    await fake.stream.start_rx(fake.record)

    blocks = 364  # as the slow-stream regression: 8 s
    burst = 310  # twelve blocks after they began arriving past their deadline
    first, last = 2 * burst, 2 * burst + 5  # three lost pairs
    try:
        await _playout_cap_preroll(fake)
        for block in range(blocks):
            await clock.elapse(max(0.0, block * 0.022 - clock.now))
            for index, size in ((2 * block, 1364), (2 * block + 1, 556)):
                if not first <= index <= last:
                    fake.send_unflagged(index, size)
        await clock.elapse(blocks * 0.022 + 0.7 - clock.now)
        delivered = [
            media_index(packet) for _, packet in fake.output if not packet.concealed
        ]
        # Everything before the loss, then the whole tail from the first
        # datagram the radio delivers at the held cursor. The catch-up before
        # the hold starts costs at most six numbers of the surviving stream:
        # the cursor is never more than twelve past the first lost one when
        # the radio is seen behind it.
        assert delivered[:first] == list(range(first))
        tail = delivered[first:]
        assert tail, "no real frame reached the callback after the loss burst"
        resumed = tail[0]
        assert first + 6 <= resumed <= first + 12
        assert tail == list(range(resumed, 2 * blocks))
        # Real frames reach AudioBus again: its heartbeat carries the arrival
        # of the newest one, not of the last frame before the loss.
        newest_arrival = (blocks - 1) * 0.022
        assert bus.last_rx_frame_monotonic == pytest.approx(newest_arrival)
        stats = fake.stream.get_audio_stats()
        assert 400 < stats["playout_delay_ms"] <= 595
        # Ingress really stops: only concealment follows the last real frame
        # and stays within the budget, the heartbeat does not move, and the
        # RX liveness timeout passes.
        await clock.elapse(RX_LIVENESS_TIMEOUT_S)
        last_real = max(
            i for i, (_, packet) in enumerate(fake.output) if not packet.concealed
        )
        trailing = fake.output[last_real + 1 :]
        assert all(packet.concealed for _, packet in trailing)
        # Mono s16le at 48 kHz.
        assert 0 < sum(len(packet.data) for _, packet in trailing) / 96_000 <= 0.600001
        assert bus.last_rx_frame_monotonic == pytest.approx(newest_arrival)
        assert clock.now - bus.last_rx_frame_monotonic >= RX_LIVENESS_TIMEOUT_S
    finally:
        await fake.stream.stop_rx()


@virtual_clock
async def test_loss_burst_on_slow_stream_without_prior_excursion_does_not_wedge_rx(
    clock: VirtualClock,
) -> None:
    """MOR-5193: three missing pairs leave the surviving stream playable."""
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT)
    await fake.stream.start_rx(fake.record)

    blocks = 364  # as the slow-stream regression: 8 s
    burst = 310
    first, last = 2 * burst, 2 * burst + 5  # three lost pairs
    try:
        for block in range(blocks):
            await clock.elapse(max(0.0, block * 0.022 - clock.now))
            for index, size in ((2 * block, 1364), (2 * block + 1, 556)):
                if not first <= index <= last:
                    fake.send_unflagged(index, size)
        await clock.elapse(blocks * 0.022 + 0.7 - clock.now)
        delivered = [
            media_index(packet) for _, packet in fake.output if not packet.concealed
        ]
        assert delivered == [
            index for index in range(2 * blocks) if not first <= index <= last
        ]
        stats = fake.stream.get_audio_stats()
        assert stats["playout_delay_ms"] <= 150
        assert stats["playout_target_ms"] <= 150
        assert stats["stale_packets_dropped"] == 0
    finally:
        await fake.stream.stop_rx()


@virtual_clock(start=_CAP_PREROLL_START)
async def test_parked_playout_reanchors_after_loss_beyond_receive_window(
    clock: VirtualClock,
) -> None:
    """A 2.2 s loss on the stereo stream parks playout, then live packets resume.

    150 datagrams/s: the loss advances the sender by 330 sequence numbers,
    but concealment parks the cursor after about 90, so the first live
    datagram lands roughly 240 numbers ahead of the parked cursor — beyond
    the 192-datagram receive window. Paced live packets must re-anchor
    playout, reach the callback, and advance the AudioBus heartbeat well
    before the 3 s liveness timeout would reopen the stream.
    """
    fake = LanAudioFake(clock)
    bus = AudioBus(IcomRadio("192.0.2.1", model="IC-7610"), monotonic=clock)
    fake.stream.add_rx_tap(bus._on_opus_packet)
    await fake.stream.start_rx(fake.record)
    try:
        await _playout_cap_preroll(fake, stereo=True)
        # 2 s of live audio, 2.2 s of loss (indexes 300..629), then live again.
        await fake.feed(5, loss=frozenset(range(300, 630)))
        delivered = [
            media_index(packet) for _, packet in fake.output if not packet.concealed
        ]
        assert delivered[:300] == list(range(300))
        tail = delivered[300:]
        assert tail, "no real frame reached the callback after the 2.2 s loss"
        assert tail == list(range(630, 750))
        # The newest live datagram arrived at 4.98 s; the heartbeat must
        # carry it, not the last frame before the loss (at 1.98 s).
        assert bus.last_rx_frame_monotonic == pytest.approx(4.98)
        assert clock.now - bus.last_rx_frame_monotonic < RX_LIVENESS_TIMEOUT_S
    finally:
        await fake.stream.stop_rx()


@virtual_clock
async def test_playout_restart_ignores_retransmits_from_before_the_gap(
    clock: VirtualClock,
) -> None:
    fake = LanAudioFake(clock)
    await fake.stream.start_rx(fake.record)
    try:
        payload_bytes = 960  # 5 ms of stereo PCM16 at 48 kHz.
        fake.send(0, payload_bytes)
        await clock.elapse(0.920)
        assert fake.stream._playout_timer is None

        resumed_at = clock.now
        fake.send(140, payload_bytes)
        fake.send(141, payload_bytes)
        await clock.elapse(0.050)
        fake.send(80, payload_bytes)
        await clock.elapse(_RX_MIN_DELAY - 0.050 + 0.001)

        delivered = [
            (when, media_index(packet))
            for when, packet in fake.output
            if not packet.concealed
        ]
        assert [index for _, index in delivered] == [0, 141]
        assert delivered[-1][0] == pytest.approx(resumed_at + _RX_MIN_DELAY)
    finally:
        await fake.stream.stop_rx()


@pytest.mark.parametrize("held_pairs", [0, 52])
@virtual_clock(start=_CAP_PREROLL_START)
@_slow_source_unrecognised
async def test_playout_recovers_after_concealment_budget_is_exhausted(
    clock: VirtualClock, held_pairs: int
) -> None:
    """Resume after losing 30 pairs, with paced ingress or a delayed burst."""
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT)
    bus = AudioBus(IcomRadio("192.0.2.1", model="IC-7610"), monotonic=clock)
    fake.stream.add_rx_tap(bus._on_opus_packet)
    await fake.stream.start_rx(fake.record)

    block_count = 430
    loss_start = 310
    first_survivor = loss_start + 30  # 660 ms of UDP loss at the capture cadence
    burst_end = first_survivor + held_pairs
    try:
        await _playout_cap_preroll(fake)
        for block in range(block_count):
            await clock.elapse(max(0.0, block * 0.022 - clock.now))
            if block == first_survivor:
                assert fake.stream._playout_timer is None
                stats = fake.stream.get_audio_stats()
                assert 400 < stats["playout_delay_ms"] <= 595
                assert bus.last_rx_frame_monotonic == pytest.approx(
                    (loss_start - 1) * 0.022
                )
                fake.send_unflagged(2 * loss_start - 1, 556)
                assert fake.stream._playout_timer is None
            if loss_start <= block < burst_end:
                continue
            # Release the held pairs together with the current live pair.
            first = first_survivor if block == burst_end else block
            for ready in range(first, block + 1):
                fake.send_unflagged(2 * ready, 1364)
                fake.send_unflagged(2 * ready + 1, 556)

        await clock.elapse(block_count * 0.022 + 0.7 - clock.now)
        delivered = [
            (when, media_index(packet))
            for when, packet in fake.output
            if not packet.concealed
        ]
        indexes = [index for _, index in delivered]
        assert indexes[: 2 * loss_start] == list(range(2 * loss_start))
        tail = indexes[2 * loss_start :]
        assert tail, "no real frame reached the callback after playout parked"
        assert tail[0] >= 2 * first_survivor
        assert tail == list(range(tail[0], 2 * block_count))
        assert all(when - (index // 2) * 0.022 <= 0.600001 for when, index in delivered)
        newest_arrival = (block_count - 1) * 0.022
        assert bus.last_rx_frame_monotonic == pytest.approx(newest_arrival)
        await clock.elapse(RX_LIVENESS_TIMEOUT_S)
        assert bus.last_rx_frame_monotonic == pytest.approx(newest_arrival)
        assert fake.stream._playout_timer is None
    finally:
        await fake.stream.stop_rx()

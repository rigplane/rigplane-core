"""Positions of received audio, from each source to a bus subscriber (MOR-6858).

LAN playout is checked against the media time of the samples themselves, not
against its own clock. The fake radio puts the datagram index into the samples.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from test_audio_transport_serial import _make_radio
from test_lan_rx_playout import LanAudioFake, media_index
from test_yaesu_audio import _make_traced_radio

from rigplane.audio import AudioPacket, AudioStream
from rigplane.audio.lan_stream import _RX_MIN_DELAY, _RxPlayoutBuffer
from rigplane.audio.media_clock import CaptureStream, MediaClock, MediaSpan
from rigplane.audio_bus import AudioBus
from rigplane.core.types import AudioCodec
from rigplane.testing.timing import ManualClock, VirtualClock, virtual_clock

#: First sample of each datagram in a 20 ms block of the fake stereo radio.
_FRAGMENT_START = (0, 341, 682)


def _span(packet: AudioPacket) -> MediaSpan:
    assert packet.span is not None
    return packet.span


def _content_offsets(output: list[tuple[float, AudioPacket]]) -> list[int]:
    """Position minus media time, in samples, for each received packet."""
    offsets = []
    for _, packet in output:
        if not packet.concealed:
            block, fragment = divmod(media_index(packet), 3)
            offsets.append(
                _span(packet).start - block * 960 - _FRAGMENT_START[fragment]
            )
    return offsets


def _lateness(output: list[tuple[float, AudioPacket]]) -> list[float]:
    """Seconds each packet was emitted after its position, from the first one."""
    late = [now - _span(packet).start / 48_000 for now, packet in output]
    return [value - late[0] for value in late]


def _assert_ordered(output: list[tuple[float, AudioPacket]]) -> None:
    """Later packets never go back or reuse a position."""
    for (_, before), (_, after) in zip(output, output[1:]):
        old, new = _span(before), _span(after)
        if new.generation == old.generation:
            assert new.start >= old.start + old.samples
        else:
            assert new.generation > old.generation
        if not after.concealed:
            assert new.samples == len(after.data) // 4


def test_clock_counts_emitted_and_skipped_samples() -> None:
    clock = MediaClock()
    first = clock.take(960)
    clock.skip(480)
    second = clock.take(100)
    assert (first.start, second.start) == (0, 1440)
    assert first.generation == second.generation

    clock.restart()
    third = clock.take(960)
    assert third.start == 0
    assert third.generation > second.generation


def test_two_clocks_never_share_a_generation() -> None:
    """A stream rebuilt after a reconnect has a new clock."""
    old, new = MediaClock(), MediaClock()
    assert new.take(1).generation > old.take(1).generation


def test_clock_restarts_only_when_the_capture_stream_changes() -> None:
    clock = MediaClock()
    spans = []
    for (generation, frame_ms), samples in zip(
        ((4, 20), (4, 20), (5, 40), (5, 40)), (960, 960, 1920, 1920), strict=True
    ):
        stream = CaptureStream(generation, frame_ms)
        span = clock.take_frame(stream, 48_000, samples)
        assert span is not None
        spans.append(span)
    assert [(span.start, span.samples) for span in spans] == [
        (0, 960),
        (960, 960),
        (0, 1920),
        (1920, 1920),
    ]
    assert spans[1].generation < spans[2].generation


def test_fractional_rate_frames_are_exact() -> None:
    """5 ms at 44100 Hz is 220 samples a frame: the driver delivers 220."""
    clock = MediaClock()
    stream = CaptureStream(7, 5)
    spans = []
    for _ in range(8):
        span = clock.take_frame(stream, 44_100, 220)
        assert span is not None
        spans.append(span)
    assert [(span.start, span.samples) for span in spans] == [
        (index * 220, 220) for index in range(8)
    ]
    assert len({span.generation for span in spans}) == 1

    assert clock.take_frame(CaptureStream(8, 5), 44_100, 220) is not None
    restarted = clock.take_frame(CaptureStream(8, 5), 44_100, 220)
    assert restarted is not None
    assert (restarted.start, restarted.samples) == (220, 220)


async def _play(clock: VirtualClock, seconds: int, **feed: Any) -> LanAudioFake:
    fake = LanAudioFake(clock)
    await fake.stream.start_rx(fake.record)
    try:
        await fake.feed(seconds, **feed)
    finally:
        await fake.stream.stop_rx()
    _assert_ordered(fake.output)
    return fake


@pytest.mark.parametrize(
    "loss",
    [
        frozenset(),
        frozenset({16, 108, 109, 200}),
        frozenset(range(300, 315)),  # 100 ms
        frozenset(range(300, 360)) | frozenset(range(600, 660)),  # 400 ms, twice
        frozenset(range(300, 435)),  # 900 ms: longer than the silence budget
    ],
    ids=["none", "single", "100ms", "400ms-twice", "900ms"],
)
@virtual_clock
async def test_lan_loss_does_not_move_the_audio_after_it(
    clock: VirtualClock, loss: frozenset[int]
) -> None:
    fake = await _play(clock, 8, loss=loss)
    assert len({_span(packet).generation for _, packet in fake.output}) == 1
    assert set(_content_offsets(fake.output)) == {0}
    assert _lateness(fake.output)[-1] == pytest.approx(0, abs=0.001)


@virtual_clock
async def test_lan_delay_that_grows_and_shrinks_leaves_no_offset(
    clock: VirtualClock,
) -> None:
    """Playout drops audio to shorten a grown delay; that is a gap too.

    Only silence it inserted while it waited for a late datagram, and repaid by
    dropping audio later, moves the content, by less than one datagram here.
    """
    fake = await _play(clock, 135, holds=((2, 0.25), (45, 0.25), (88, 0.25)))
    received = [media_index(p) for _, p in fake.output if not p.concealed]
    assert len(received) < 135 * 150  # it did shorten the delay
    late = _lateness(fake.output)
    assert max(late) > 0.1
    assert late[-1] == pytest.approx(0, abs=0.001)
    offsets = _content_offsets(fake.output)
    assert min(offsets) == 0
    assert max(offsets) <= 341


@virtual_clock
async def test_lan_late_wakeup_leaves_a_gap(clock: VirtualClock) -> None:
    fake = LanAudioFake(clock)
    await fake.stream.start_rx(fake.record)
    try:
        for index in range(60):
            fake.send(index, 1112 if index % 3 == 2 else 1364)
        clock.advance(0.8)  # the loop is busy past the first deadlines
        await clock.elapse(1.0)
    finally:
        await fake.stream.stop_rx()
    assert fake.stream.get_audio_stats()["late_playout_packets_dropped"]
    _assert_ordered(fake.output)
    assert set(_content_offsets(fake.output)) == {0}


@virtual_clock
async def test_lan_pause_of_unknown_length_starts_a_new_generation(
    clock: VirtualClock,
) -> None:
    fake = await _play(clock, 8, loss=frozenset(range(300, 900)))  # 4 s
    received = [_span(p) for _, p in fake.output if not p.concealed]
    generations = sorted({span.generation for span in received})
    assert len(generations) == 2
    after = [span for span in received if span.generation == generations[1]]
    assert after[0].start == 0
    assert len(after) == 300


@virtual_clock
async def test_lan_opus_positions_come_from_the_toc(clock: VirtualClock) -> None:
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
    finally:
        await fake.stream.stop_rx()
    spans = [_span(p) for _, p in fake.output]
    assert [(span.start, span.samples) for span in spans] == [
        (0, 960),
        (960, 1920),
        (2880, 1920),  # codec concealment
        (0, 960),  # nobody knows how long the lost packet was
    ]
    assert spans[2].generation < spans[3].generation


def _up_to_last_received(output: list[tuple[float, AudioPacket]]) -> list[AudioPacket]:
    """Without the concealment that follows when the sender stops."""
    packets = [packet for _, packet in output]
    while packets and packets[-1].concealed:
        packets.pop()
    return packets


@virtual_clock
async def test_lan_late_opus_packet_of_another_length(
    clock: VirtualClock,
) -> None:
    """An Opus packet twice as long as its neighbours comes out of order.

    While it is still buffered, every position stays exact. After its slot was
    concealed with the usual length, nobody can tell how far the next packet is,
    so a new generation starts.
    """
    twenty = b"\xf8\xff\xfe"
    forty = b"\xf9\xff\xfe\xff\xfe"

    reordered = LanAudioFake(clock)
    reordered.stream = AudioStream(reordered.transport, rx_codec=AudioCodec.OPUS_1CH)
    await reordered.stream.start_rx(reordered.record)
    try:
        reordered.send_payload(0, twenty)
        reordered.send_payload(2, twenty)
        reordered.send_payload(1, forty)  # reordered, twice as long
        await clock.elapse(0.5)
    finally:
        await reordered.stream.stop_rx()
    output = _up_to_last_received(reordered.output)
    spans = [_span(p) for p in output]
    assert [(span.start, span.samples) for span in spans] == [
        (0, 960),
        (960, 1920),
        (2880, 960),
    ]
    assert [p.concealed for p in output] == [False] * 3
    assert len({span.generation for span in spans}) == 1

    concealed = LanAudioFake(clock)
    concealed.stream = AudioStream(concealed.transport, rx_codec=AudioCodec.OPUS_1CH)
    await concealed.stream.start_rx(concealed.record)
    try:
        concealed.send_payload(0, twenty)
        await clock.elapse(0.02)
        concealed.send_payload(1, twenty)
        await clock.elapse(0.04)
        concealed.send_payload(3, twenty)  # 2 is missing
        await clock.elapse_until(
            lambda: any(packet.concealed for _, packet in concealed.output),
            limit=1.0,
        )
        concealed.send_payload(2, forty)  # after its slot
        # The sender goes on in the usual length; 7 never comes.
        for seq in (4, 5, 6, 8, 9):
            await clock.elapse(0.02 if seq != 8 else 0.04)
            concealed.send_payload(seq, twenty)
        await clock.elapse(0.3)
    finally:
        await concealed.stream.stop_rx()
    output = _up_to_last_received(concealed.output)
    spans = [_span(p) for p in output]
    assert [(span.start, span.samples) for span in spans] == [
        (0, 960),
        (960, 960),
        (1920, 960),
        (0, 960),
        (960, 960),
        (1920, 960),
        (2880, 960),
        (3840, 960),  # 7: once the length varied, nobody can tell again
        (0, 960),
        (960, 960),
    ]
    assert [seq for seq, p in enumerate(output) if p.concealed] == [2, 7]
    assert [span.generation - spans[0].generation for span in spans] == (
        [0] * 3 + [1] * 5 + [2] * 2
    )


@pytest.mark.parametrize(
    ("frames", "lost", "known"),
    [
        ((20, 20, 20, 20), 20, True),
        ((10, 10, 10, 10), 10, True),
        ((20, 40, 20, 40), 20, False),
    ],
)
@virtual_clock
async def test_lan_opus_loss_is_known_only_for_a_constant_length(
    clock: VirtualClock, frames: tuple[int, ...], lost: int, known: bool
) -> None:
    packet = {10: b"\xf0\xff\xfe", 20: b"\xf8\xff\xfe", 40: b"\xf9\xff\xfe\xff\xfe"}
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(fake.transport, rx_codec=AudioCodec.OPUS_1CH)
    await fake.stream.start_rx(fake.record)
    try:
        for index, ms in enumerate(frames):
            fake.send_payload(index, packet[ms])
            await clock.elapse(ms / 1000)
        await clock.elapse(lost / 1000)
        fake.send_payload(len(frames) + 1, packet[lost])
        await clock.elapse(0.3)
    finally:
        await fake.stream.stop_rx()
    first, *_, last = [_span(p) for _, p in fake.output if not p.concealed]
    assert (last.generation == first.generation) is known
    assert last.start == ((sum(frames) + lost) * 48 if known else 0)


@pytest.mark.parametrize("lengths", [(20, 40, 20, 20), (40, None, 20, 20)])
@virtual_clock
async def test_lan_opus_varied_lengths_forget_the_pattern(
    clock: VirtualClock, lengths: tuple[int | None, ...]
) -> None:
    """Two lengths were seen, so a lost packet's length stays unknown."""
    packet = {20: b"\xf8\xff\xfe", 40: b"\xf9\xff\xfe\xff\xfe"}
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(fake.transport, rx_codec=AudioCodec.OPUS_1CH)
    await fake.stream.start_rx(fake.record)
    try:
        for index, ms in enumerate(lengths):
            if ms is not None:
                fake.send_payload(index, packet[ms])
            await clock.elapse((ms or 20) / 1000)
        await clock.elapse(20 / 1000)  # packet 4 is lost
        fake.send_payload(5, packet[20])
        await clock.elapse(0.3)
    finally:
        await fake.stream.stop_rx()
    *_, previous, last = [_span(p) for _, p in fake.output if not p.concealed]
    assert last.generation > previous.generation
    assert last.start == 0


def test_opus_packet_that_misses_its_slot_still_counts_as_another_length() -> None:
    """It arrives after its slot ended and before the delayed timer runs."""
    twenty, forty = b"\xf8\xff\xfe", b"\xf9\xff\xfe\xff\xfe"
    clock = ManualClock()
    buffer = _RxPlayoutBuffer(AudioCodec.OPUS_1CH, 48_000, clock)

    def push(seq: int, data: bytes) -> None:
        buffer.push(AudioPacket(0x9781, seq, data, received_at=clock()), clock())

    played: dict[int, MediaSpan] = {}

    def play(until: float) -> None:
        while (deadline := buffer.deadline) is not None and deadline <= until:
            clock.advance(max(0.0, deadline - clock()))
            packet = buffer.pop(clock())
            if packet is not None and not packet.concealed:
                played[packet.send_seq] = _span(packet)

    for seq in (0, 1, 3, 5):  # 4 never comes
        push(seq, twenty)
    play(_RX_MIN_DELAY + 0.030)
    assert sorted(played) == [0, 1]
    clock.advance(0.075)
    push(2, forty)
    play(1.0)
    assert sorted(played) == [0, 1, 3, 5]
    assert played[0].generation == played[3].generation < played[5].generation
    assert (played[3].start, played[5].start) == (80 * 48, 0)


@virtual_clock
async def test_lan_loss_at_a_layout_change_starts_a_new_generation(
    clock: VirtualClock,
) -> None:
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(
        fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT, rx_sample_rate=48_000
    )
    await fake.stream.start_rx(fake.record)
    try:
        for index in range(40):
            await clock.elapse(index // 2 / 50 - clock.now)
            sizes = (1364, 556) if index < 20 else (1200, 720)
            if index != 20:
                fake.send_unflagged(index, sizes[index % 2])
        await clock.elapse(0.5)
    finally:
        await fake.stream.stop_rx()
    spans = {media_index(p): _span(p) for _, p in fake.output if not p.concealed}
    assert spans[19].generation < spans[21].generation == spans[39].generation
    assert (spans[21].start, spans[22].start, spans[39].start) == (0, 360, 9 * 960)


@pytest.mark.parametrize("lost", [{50}, {51}, {50, 51}, {51, 60, 71, 83, 95}])
@virtual_clock
async def test_lan_loss_in_unflagged_blocks_keeps_the_positions(
    clock: VirtualClock, lost: set[int]
) -> None:
    """The G7250 sends 1364 + 556 bytes per block and does not flag the first."""
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(
        fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT, rx_sample_rate=48_000
    )
    await fake.stream.start_rx(fake.record)
    try:
        for index in range(200):
            await clock.elapse(index // 2 / 50 - clock.now)
            if index not in lost:
                fake.send_unflagged(index, 556 if index % 2 else 1364)
        await clock.elapse(0.5)
    finally:
        await fake.stream.stop_rx()
    received = [(media_index(p), _span(p)) for _, p in fake.output if not p.concealed]
    assert len(received) == 200 - len(lost)
    assert {
        span.start - (index // 2 * 960 + index % 2 * 682) for index, span in received
    } == {0}
    assert len({span.generation for _, span in received}) == 1


@virtual_clock
async def test_lan_loss_before_the_block_layout_is_known_starts_a_new_generation(
    clock: VirtualClock,
) -> None:
    fake = LanAudioFake(clock)
    fake.stream = AudioStream(
        fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT, rx_sample_rate=48_000
    )
    await fake.stream.start_rx(fake.record)
    try:
        for index in (0, 2, 3, 4, 5):
            fake.send_unflagged(index, 556 if index % 2 else 1364)
        await clock.elapse(0.5)
    finally:
        await fake.stream.stop_rx()
    spans = [_span(p) for _, p in fake.output if not p.concealed]
    assert spans[0].generation < spans[1].generation
    assert [span.start for span in spans[1:]] == [0, 682, 960, 1642]


@virtual_clock
async def test_restarted_lan_stream_is_a_new_generation(clock: VirtualClock) -> None:
    first = await _play(clock, 1)
    fake = LanAudioFake(clock)
    await fake.stream.start_rx(fake.record)
    try:
        fake.send(0, 1364)
        await clock.elapse(0.2)
    finally:
        await fake.stream.stop_rx()
    newer, older = _span(fake.output[0][1]), _span(first.output[-1][1])
    assert newer.generation > older.generation


async def _icom_usb(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any, Callable[[bytes], None], bytes]:
    radio, driver = _make_radio()  # IC-7610: its audio is labelled stereo
    return radio, driver, driver.emit_rx_pcm, b"\x01\x02\x03\x04"


async def _yaesu_usb(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any, Callable[[bytes], None], bytes]:
    radio, driver = _make_traced_radio(monkeypatch)
    return radio, driver, driver.inject_rx_frame, b"\x01\x02"


@pytest.mark.parametrize("source", [_icom_usb, _yaesu_usb], ids=["icom", "yaesu"])
async def test_usb_capture_counts_frames_until_the_stream_is_replaced(
    source: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio, driver, emit, sample = await source(monkeypatch)
    frame = sample * 960
    driver.rx_capture = CaptureStream(1, 20)
    packets: list[AudioPacket] = []
    await radio.connect()
    await radio.start_rx(packets.append)
    try:
        emit(frame)
        emit(frame)
        # E.g. the duplex handoff around TX, which brings its own frame length.
        driver.rx_capture = CaptureStream(2, 40)
        emit(sample * 1920)
    finally:
        await radio.stop_rx()
        await radio.disconnect()
    spans = [_span(packet) for packet in packets]
    assert [(span.start, span.samples) for span in spans] == [
        (0, 960),
        (960, 960),
        (0, 1920),
    ]
    assert spans[0].generation == spans[1].generation < spans[2].generation


@pytest.mark.parametrize("source", [_icom_usb, _yaesu_usb], ids=["icom", "yaesu"])
async def test_short_usb_frame_has_no_position_and_restarts_the_next(
    source: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capture that fell back to another rate has no honest position."""
    radio, driver, emit, sample = await source(monkeypatch)
    driver.rx_capture = CaptureStream(1, 20)
    packets: list[AudioPacket] = []
    await radio.connect()
    await radio.start_rx(packets.append)
    try:
        emit(sample * 960)
        emit(sample * 480)
        emit(sample * 960)
    finally:
        await radio.stop_rx()
        await radio.disconnect()
    first = _span(packets[0])
    assert (first.start, first.samples) == (0, 960)
    assert packets[1].span is None
    third = _span(packets[2])
    assert third.start == 0
    assert third.generation > first.generation


async def test_frame_the_encoder_refuses_leaves_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio, driver = _make_radio()
    encoded = iter([b"a", None, b"c"])

    class _Encoder:
        def pcm_to_opus(self, _pcm: bytes) -> bytes:
            packet = next(encoded)
            if packet is None:
                raise RuntimeError("encoder failed")
            return packet

    monkeypatch.setattr(radio, "_serial_codec_is_opus", lambda: True)
    monkeypatch.setattr(radio, "_serial_audio_channels_for_codec", lambda: 1)
    monkeypatch.setattr(radio, "_get_pcm_transcoder", lambda **_: _Encoder())
    packets: list[AudioPacket] = []
    await radio.connect()
    await radio.start_rx(packets.append)
    try:
        for _ in range(3):
            driver.emit_rx_pcm(b"\x01\x02" * 960)
    finally:
        await radio.stop_rx()
        await radio.disconnect()
    assert [(p.data, _span(p).start) for p in packets] == [(b"a", 0), (b"c", 1920)]


async def test_packet_evicted_by_the_bus_leaves_a_gap() -> None:
    class _Radio:
        async def start_rx(self, _callback: object) -> None: ...

        async def stop_rx(self) -> None: ...

    bus = AudioBus(_Radio())  # type: ignore[arg-type]
    clock = MediaClock()
    async with bus.subscribe(name="slow", queue_size=2) as sub:
        for seq in range(4):
            bus._on_opus_packet(
                AudioPacket(ident=0x80, send_seq=seq, data=b"", span=clock.take(960))
            )
        kept = [sub.get_nowait() for _ in range(2)]
    assert [packet.span.start for packet in kept if packet and packet.span] == [
        1920,
        2880,
    ]

"""Playback by media position (MOR-6858): replayed arrivals on a simulated clock.

The source sound is a ramp that names its own millisecond, so the output itself
tells which moment of the radio it carries. Nothing here waits.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable, Iterable
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from rigplane.audio.backend import (
    AudioDeviceId,
    AudioDeviceInfo,
    FakeAudioBackend,
    PortAudioBackend,
    TimelineTxStream,
)
from rigplane.audio.media_clock import MediaSpan
from rigplane.audio.media_timeline import MediaTimeline

RATE = 48_000
FRAME = RATE // 50
MS = RATE // 1000
NETWORK_S = 0.03


def _sound(start: int, count: int) -> np.ndarray:
    return (1 + np.arange(start, start + count) // MS % 32_000).astype(np.int16)


class Played:
    """What came out: for every millisecond the source millisecond, or 0."""

    def __init__(self, output: np.ndarray, timeline: MediaTimeline, ppm: float) -> None:
        self.timeline = timeline
        self.marks = output[MS // 2 :: MS].astype(int)
        # Output time on the source's clock.
        self.at_ms = np.arange(len(self.marks)) / (1 + ppm * 1e-6)
        self.heard = self.marks > 0
        self.first = int(np.argmax(self.heard))

    def silence_ms(self, start_s: float = 0.0) -> int:
        after = np.arange(len(self.marks)) >= max(self.first, start_s * 1000)
        return int((after & ~self.heard).sum())

    def delay_ms(self, start_s: float = 0.0, end_s: float = 1e9) -> tuple[float, float]:
        part = self.heard & (self.at_ms >= start_s * 1000) & (self.at_ms < end_s * 1000)
        delay = (self.at_ms - (self.marks - 1) + 16_000) % 32_000 - 16_000
        return float(delay[part].min()), float(delay[part].max())


def _replay(
    arrivals: Iterable[tuple[float, int]],
    seconds: float,
    *,
    ppm: float = 0.0,
    generation: Callable[[int], int] = lambda _index: 1,
) -> Played:
    """Play ``(arrival time, frame number)``; the device clock runs ``ppm`` fast."""
    timeline = MediaTimeline(np, RATE, 1)
    queue = sorted(arrivals)
    blocks: list[np.ndarray] = []
    step = 0.02 / (1 + ppm * 1e-6)
    place = 0
    for block in range(int(seconds / step)):
        now = block * step
        while place < len(queue) and queue[place][0] <= now:
            at, index = queue[place]
            place += 1
            span = MediaSpan(generation(index), index * FRAME, FRAME)
            timeline.write(at, span, _sound(index * FRAME, FRAME).reshape(-1, 1))
        out = timeline.read(now, FRAME)
        blocks.append(np.zeros(FRAME, np.int16) if out is None else out[:, 0])
    return Played(np.concatenate(blocks), timeline, ppm)


def _on_time(count: int) -> list[tuple[float, int]]:
    return [((index + 1) * 0.02 + NETWORK_S, index) for index in range(count)]


def test_an_undisturbed_stream_plays_unbroken_at_one_delay() -> None:
    played = _replay(_on_time(1500), 30)
    assert played.silence_ms() == 0
    low, high = played.delay_ms()
    assert high - low <= 1
    assert 300 <= low <= 360


def test_a_lost_frame_is_silence_of_its_own_length_and_moves_nothing() -> None:
    chance = random.Random(11)
    arrivals = [
        item for item in _on_time(3000) if item[1] < 50 or chance.random() >= 0.03
    ]
    lost = 3000 - len(arrivals)
    assert lost > 50
    played = _replay(arrivals, 60)
    assert played.silence_ms() == 20 * lost
    low, high = played.delay_ms()
    assert high - low <= 1
    assert played.timeline.anchors == 1


def test_repeated_and_reordered_frames_play_once_in_their_place() -> None:
    arrivals = _on_time(1000)
    arrivals += [(at + 0.005, index) for at, index in arrivals[::7]]
    arrivals = [(at + 0.05 * (index % 11 == 0), index) for at, index in arrivals]
    played = _replay(arrivals, 20)
    assert played.silence_ms() == 0
    low, high = played.delay_ms()
    assert high - low <= 1


def test_an_old_first_burst_does_not_set_the_delay() -> None:
    arrivals = [(max(at, 0.53), index) for at, index in _on_time(1000)]
    clean = _replay(_on_time(1000), 20)
    played = _replay(arrivals, 20)
    assert played.delay_ms(2)[1] <= clean.delay_ms(2)[1] + 1


@pytest.mark.parametrize("read_first", [True, False])
def test_audio_that_waited_through_an_outage_is_forgotten(read_first: bool) -> None:
    """A burst nobody read, then silence past the outage: it never plays.

    The first read or write after the outage forgets the burst, so playback
    starts with the next audio of the same generation at its usual delay.
    """
    timeline = MediaTimeline(np, RATE, 1)
    for index in range(10):
        timeline.write(
            index * 0.02,
            MediaSpan(1, index * FRAME, FRAME),
            _sound(index * FRAME, FRAME).reshape(-1, 1),
        )
    if read_first:
        assert timeline.read(1.5, FRAME) is None
    heard: list[int] = []
    for block in range(75):
        now = 1.5 + (block + 1) * 0.02
        index = 10 + block
        timeline.write(
            now,
            MediaSpan(1, index * FRAME, FRAME),
            _sound(index * FRAME, FRAME).reshape(-1, 1),
        )
        out = timeline.read(now, FRAME)
        heard.append(0 if out is None else int(out[MS // 2, 0]))
    first = next(block for block, mark in enumerate(heard) if mark)
    # The usual delay: about fifteen 20 ms blocks after the audio resumes.
    assert first <= 20
    # Only the audio after the outage plays; the stale burst never does.
    assert all(mark == 0 or mark >= 201 for mark in heard)
    assert timeline.anchors == 1


def test_sound_held_back_by_a_cut_is_not_played_afterwards() -> None:
    """Lead D's rows: today's player starts with 0.3-0.5 s of sound that is 5 s old."""
    arrivals = [
        (15.0 + (index - 500) * 0.001 if 10 <= at < 15 else at, index)
        for at, index in _on_time(1500)
    ]
    played = _replay(arrivals, 30)
    low, high = played.delay_ms()
    assert high - low <= 1
    # Silent only while nothing on time was there: the cut less the buffer.
    assert 4600 <= played.silence_ms() <= 5000
    assert played.silence_ms(15.4) == 0
    assert played.timeline.anchors == 1


@pytest.mark.parametrize("later", [0.37, 0.45, 1.0])
def test_a_path_that_stays_slower_is_followed_within_a_second(later: float) -> None:
    """MOR-7124: on the real relay this was nine seconds of silence."""
    arrivals = [(at + later * (at > 20), index) for at, index in _on_time(3000)]
    played = _replay(arrivals, 60)
    assert played.timeline.anchors == 2
    assert played.silence_ms(20 + later + 1.5) == 0
    low, high = played.delay_ms(20 + later + 1.5)
    assert high - low <= 1
    assert played.silence_ms() <= 1000 * later + 1100


def test_a_path_later_by_more_is_followed_after_the_long_window() -> None:
    arrivals = [(at + 1.5 * (at > 20), index) for at, index in _on_time(3000)]
    played = _replay(arrivals, 60)
    assert played.timeline.anchors == 2
    assert played.silence_ms(33) == 0
    assert 10_000 <= played.silence_ms() <= 12_500


@pytest.mark.parametrize("jitter", [0.02, 0.06])
def test_an_uneven_slower_path_is_followed_within_a_second_too(jitter: float) -> None:
    chance = random.Random(5)
    arrivals = [
        (at + (0.5 + chance.uniform(0, jitter)) * (at > 20), index)
        for at, index in _on_time(3000)
    ]
    played = _replay(arrivals, 60)
    assert played.timeline.anchors == 2
    assert played.silence_ms(22.2) == 0


def test_a_short_slow_spell_costs_a_second_and_leaves_no_delay() -> None:
    clean = _replay(_on_time(2000), 40)
    arrivals = [(at + 0.45 * (20 < at < 24), index) for at, index in _on_time(2000)]
    played = _replay(arrivals, 40)
    assert played.silence_ms() <= 1600
    assert played.silence_ms(30) == 0
    assert abs(played.delay_ms(30)[1] - clean.delay_ms(30)[1]) <= 100


@pytest.mark.parametrize(
    ("cut", "speed"), [(0.9, 1.1), (1.1, 1.15), (2.0, 1.3), (2.0, 1.5), (2.0, 3.0)]
)
def test_old_sound_that_catches_up_slowly_is_not_played(
    cut: float, speed: float
) -> None:
    """After a cut the sound that waited comes at ``speed`` times its own pace."""
    arrivals = [
        (max(at, 10 + cut + (at - 10) / speed) if at > 10 else at, index)
        for at, index in _on_time(1500)
    ]
    played = _replay(arrivals, 30)
    low, high = played.delay_ms()
    assert high - low <= 1
    assert played.timeline.anchors == 1


def test_two_old_packets_ahead_of_a_burst_are_no_slower_path() -> None:
    held = {498: 11.11, 499: 12.03}
    arrivals = [
        (held.get(index, 12.031 + (index - 500) * 1e-4), index)
        if 498 <= index < 600
        else (at, index)
        for at, index in _on_time(1500)
    ]
    played = _replay(arrivals, 30)
    low, high = played.delay_ms()
    assert high - low <= 1
    assert played.timeline.anchors == 1


@pytest.mark.parametrize("pieces", [(513,), (513, 539), (513, 539, 565)])
def test_dense_pieces_of_sound_from_an_outage_are_not_played(
    pieces: tuple[int, ...],
) -> None:
    """A 5 s outage; the held sound comes in lumps half a second apart."""

    def arrives(index: int, at: float) -> float:
        lump = sum(index >= first for first in pieces)
        return max(at, 15.001 + lump * 0.52 + (index % 26) * 1e-4)

    arrivals = [
        (arrives(index, at) if index >= 500 else at, index)
        for at, index in _on_time(1500)
    ]
    played = _replay(arrivals, 30)
    low, high = played.delay_ms()
    assert high - low <= 1
    assert played.timeline.anchors == 1


def test_a_few_packets_on_time_do_not_hold_up_a_slower_path() -> None:
    """One packet a second is early and plays; the cursor must still go back."""

    def later(index: int) -> float:
        if index % 46 == 3:
            return 0.27
        return 0.427 if index % 46 == 0 else 0.43

    arrivals = [(at + later(index) * (at > 20), index) for at, index in _on_time(3000)]
    played = _replay(arrivals, 60)
    assert played.timeline.anchors == 2
    assert played.silence_ms(22.5) == 0
    # The marks start again every 32 s; a step back means sound that plays twice.
    steps = np.diff(played.marks[played.heard]) % 32_000
    assert steps.max() < 16_000


def test_sound_far_ahead_is_taken_once_nothing_is_left_to_play() -> None:
    """The source went on while the consumer stood still, for example asleep."""
    arrivals = [(at, index + 250 * (index >= 500)) for at, index in _on_time(1000)]
    played = _replay(arrivals, 20)
    assert played.timeline.anchors == 2
    assert played.silence_ms(11.5) == 0


@pytest.mark.parametrize("ppm", [150.0, -150.0, 500.0, -500.0])
def test_a_device_clock_that_drifts_keeps_the_delay_without_breaks(ppm: float) -> None:
    played = _replay(_on_time(15_000), 299, ppm=ppm)
    assert played.silence_ms() == 0
    low, high = played.delay_ms()
    assert high - low <= abs(ppm) * 0.08


def test_a_newer_generation_starts_anew_and_the_older_one_is_over() -> None:
    arrivals = [*_on_time(1000), (10.5, 480)]  # a straggler of the first generation
    played = _replay(arrivals, 20, generation=lambda index: 1 + (index >= 500))
    assert played.timeline.anchors == 2
    assert played.silence_ms(10.5) == 0
    assert played.timeline.late_samples >= FRAME


def test_a_path_later_by_less_than_a_frame_is_followed_too() -> None:
    # 19 of 20 ms of every frame come too late: 1 ms of sound per frame is no sound.
    late = 0.3 + 0.02 - 0.001
    arrivals = [(at + late * (at > 20), index) for at, index in _on_time(3000)]
    played = _replay(arrivals, 60)
    assert played.timeline.anchors == 2
    assert played.silence_ms(33) == 0


def test_a_slower_path_that_also_loses_most_frames_is_followed() -> None:
    arrivals = [
        (at + 0.45 * (at > 20), index)
        for at, index in _on_time(3000)
        if at < 20 or index % 3 == 0
    ]
    played = _replay(arrivals, 60)
    assert played.timeline.anchors == 2
    assert played.silence_ms(35) < 0.7 * 25_000


def test_old_sound_after_an_outage_does_not_count_as_a_slower_path() -> None:
    # The last frame on time is just inside the ten seconds, all others are late.
    timeline = MediaTimeline(np, RATE, 1)
    pcm = np.ones((FRAME, 1), np.int16)
    queue = [item for item in _on_time(1250) if item[0] <= 10.05 or item[0] > 20.03]
    burst = [(20.04 + n * 0.001, 970 + n) for n in range(9)]
    queue = sorted(queue + burst)
    for block in range(1250):
        now = block * 0.02
        while queue and queue[0][0] <= now:
            at, index = queue.pop(0)
            timeline.write(at, MediaSpan(1, index * FRAME, FRAME), pcm)
        timeline.read(now, FRAME)
    assert timeline.late_samples > 0
    assert timeline.anchors == 1


def _device(
    asks_at: Iterable[float], arrivals: list[tuple[float, int]] | None = None
) -> list[tuple[float, int]]:
    """``(time, delay in ms)`` of every block with sound; -1 for a silent one."""
    timeline = MediaTimeline(np, RATE, 1)
    queue = arrivals or _on_time(1200)  # longer than every device here asks
    heard: list[tuple[float, int]] = []
    for now in asks_at:
        while queue and queue[0][0] <= now:
            at, index = queue.pop(0)
            pcm = _sound(index * FRAME, FRAME).reshape(-1, 1)
            timeline.write(at, MediaSpan(1, index * FRAME, FRAME), pcm)
        out = timeline.read(now, FRAME)
        if out is not None:
            mark = int(out[0, 0])
            heard.append((now, round(now * 1000) - mark + 1 if mark else -1))
    assert timeline.anchors == 1
    return heard


def _asks_with_a_pause(pause: float) -> list[float]:
    asks = [block * 0.02 for block in range(400)]
    return asks + [asks[-1] + 0.02 + pause + block * 0.02 for block in range(400)]


@pytest.mark.parametrize("pause", [0.06, 0.13, 0.26, 0.48, 0.52, 5.0])
def test_a_device_that_stood_still_goes_on_with_the_present_sound(pause: float) -> None:
    heard = _device(_asks_with_a_pause(pause))
    before = [delay for at, delay in heard if at < 7.9]
    # Two windows after a short pause no more than 100 ms of it are left.
    after = [delay for at, delay in heard if at > 8 + pause + 4.1]
    assert max(before) - min(before) <= 1
    assert len(after) > 180
    assert max(after) <= max(before) + 101
    assert min(after) >= min(before) - 21
    # No sound that was on time is missing after the pause.
    assert all(delay > 0 for at, delay in heard if at > 8 + pause + 0.02)


def test_a_pause_in_the_middle_of_an_outage_leaves_no_delay_behind() -> None:
    arrivals = [item for item in _on_time(1000) if not 7.5 < item[0] < 10.5]
    heard = _device(_asks_with_a_pause(0.26), arrivals)
    before = max(delay for at, delay in heard if at < 7.4)
    after = [delay for at, delay in heard if at > 15]
    assert 0 < min(after) and max(after) <= before + 21


@pytest.mark.parametrize("start", [10.0, 10.5, 11.0, 11.5])
def test_one_early_packet_after_an_outage_does_not_move_the_sound(start: float) -> None:
    # The path takes 450 ms; the first packet after the outage comes in 30 ms.
    back = start + 3
    arrivals = [
        (at if back <= at < back + 0.02 else at + 0.42, index)
        for at, index in _on_time(1500)
    ]
    kept = [item for item in arrivals if not start <= item[0] < back]
    played = _replay(kept, 28)
    assert played.timeline.anchors == 1
    assert played.silence_ms(back + 0.5) == 0


def test_a_device_that_changes_its_rhythm_does_not_move_the_sound() -> None:
    # Five blocks at once every 100 ms, one bunch 150 ms late, then single blocks.
    bunches = [max(0.1 * n, 8.15 * (n >= 80)) for n in range(120)]
    asks = [at + n * 1e-4 for at in bunches for n in range(5)]
    asks += [12.0 + n * 0.02 for n in range(300)]
    heard = _device(asks)
    at_bunches = [d for at, d in heard if at < 12 and abs(at * 10 % 1) < 1e-4]
    at_bunches += [d for at, d in heard if at >= 12]
    assert len(at_bunches) > 350
    assert max(at_bunches) - min(at_bunches) <= 1


def test_a_change_of_the_block_size_does_not_steer_the_clock() -> None:
    timeline = MediaTimeline(np, RATE, 1)
    queue = _on_time(2000)
    now, ratios = 0.0, []
    while now < 39:
        while queue and queue[0][0] <= now:
            at, index = queue.pop(0)
            pcm = np.ones((FRAME, 1), np.int16)
            timeline.write(at, MediaSpan(1, index * FRAME, FRAME), pcm)
        size = FRAME // 4 if now < 20 else FRAME // 2
        timeline.read(now, size)
        now += size / RATE
        ratios.append(abs(timeline.ratio - 1))
    assert max(ratios) < 20e-6


def test_waiting_audio_stays_bounded_while_the_device_does_not_ask() -> None:
    timeline = MediaTimeline(np, RATE, 1)
    for at, index in _on_time(5000):
        for _repeat in range(2):
            timeline.write(
                at, MediaSpan(1, index * FRAME, FRAME), np.ones((FRAME, 1), np.int16)
            )
    assert len(timeline._waiting) <= 16


# -- the output stream ------------------------------------------------------


class _Device:
    def __init__(self) -> None:
        self.callback: Any = None
        self.OutputStream = self._open

    def _open(self, **kwargs: Any) -> SimpleNamespace:
        self.callback = kwargs["callback"]
        return SimpleNamespace(
            start=lambda: None, stop=lambda: None, close=lambda: None
        )


def test_the_output_stream_plays_stereo_by_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    monkeypatch.setattr(
        "rigplane.audio.backend.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    device = _Device()
    stream = PortAudioBackend(dependency_loader=lambda: (device, np)).open_tx(
        AudioDeviceId(0), sample_rate=RATE, channels=2, playout="timeline"
    )

    def play() -> np.ndarray:
        block = np.full((FRAME, 2), 7, np.int16)
        device.callback(block, FRAME, None, None)
        return block

    async def run() -> None:
        await stream.start()
        assert not play().any()
        heard: list[int] = []
        for index in range(100):
            clock[0] += 0.02
            if index != 60:
                mono = _sound(index * FRAME, FRAME)
                frame = np.stack([mono, -mono], axis=1).tobytes()
                # A concealed unit can hold more than its position covers.
                await stream.write_media(
                    frame + frame[:400], MediaSpan(1, index * FRAME, FRAME)
                )
            block = play()
            if index > 20:
                assert (block[:, 1] == -block[:, 0]).all()
                heard.append(block[0, 0])
        # Frame after frame, with one hole at the lost one.
        assert heard.count(0) == 1
        place = heard.index(0)
        assert np.diff(heard[:place]).tolist() == [20] * (place - 1)
        assert heard[place + 1] == heard[place - 1] + 40
        health = stream.write_health
        assert health.callback_consumed_audio_ms > 1500
        assert health.callback_silence_audio_ms == 20.0
        assert (health.callback_underrun_events, health.refill_events) == (1, 0)
        assert health.fill_target_ms == 300.0
        with pytest.raises(RuntimeError, match="write_media"):
            await stream.write(b"\x00\x00\x00\x00")
        assert await stream.discard_queued() >= 14
        assert stream.write_health.discarded_audio_ms >= 280
        assert not play().any()
        await stream.stop()

    asyncio.run(run())


def test_only_timeline_streams_take_positions() -> None:
    backend = PortAudioBackend(dependency_loader=lambda: (_Device(), np))
    plain = backend.open_tx(AudioDeviceId(0), sample_rate=RATE, channels=1)
    timeline = backend.open_tx(
        AudioDeviceId(0), sample_rate=RATE, channels=1, playout="timeline"
    )
    assert not isinstance(plain, TimelineTxStream)
    assert isinstance(timeline, TimelineTxStream)
    assert not hasattr(plain, "write_media")

    fake = FakeAudioBackend(devices=[AudioDeviceInfo(id=AudioDeviceId(0), name="fake")])
    fake_plain = fake.open_tx(AudioDeviceId(0))
    fake_timeline = fake.open_tx(AudioDeviceId(0), playout="timeline")
    assert not isinstance(fake_plain, TimelineTxStream)
    assert isinstance(fake_timeline, TimelineTxStream)
    assert not hasattr(fake_plain, "write_media")

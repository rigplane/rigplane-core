"""Deterministic arrival traces for LAN RX playout (Refs MOR-5673).

The G7250 fixture contains timestamps, payload lengths, sequence numbers and
identifiers only; no audio samples or network addresses are recorded.
"""

import json
import math
import random
import statistics
import struct
from collections.abc import Callable
from pathlib import Path

import pytest

from rigplane.audio import AudioPacket
from rigplane.audio.lan_stream import (
    _RX_CALM_WINDOW,
    _RX_DECAY_RATE,
    _RX_HEADROOM,
    _RX_MAX_DELAY,
    _RX_MIN_DELAY,
    _RxDatagram,
    _RxPlayoutBuffer,
)
from rigplane.core.types import AudioCodec
from rigplane.testing.timing import ManualClock

# Arrival rows are (time, payload bytes, wire sequence, ident).
Arrival = tuple[float, int, int, int]


def replay(
    arrivals: list[Arrival],
    duration: float,
    *,
    pop_latency: float = 0,
    include_paced: bool = False,
) -> dict[str, float]:
    """Drive ingress and the one-shot deadline timer on a single fake clock.

    Drain the final buffer for 600 ms, but count concealment only inside the
    observation window. Count each wire sequence only once, including resends.
    """
    clock = ManualClock()
    buffer = _RxPlayoutBuffer(AudioCodec.PCM_1CH_16BIT, 48_000, clock)
    arrivals = sorted(
        (row for row in arrivals if row[0] < duration), key=lambda row: row[0]
    )
    arrived: dict[int, int] = {}
    real = concealed = 0
    targets: list[float] = []
    delays: list[float] = []
    last_real_at: float | None = None
    max_real_gap = 0.0
    index = 0
    end = duration + 0.600
    while True:
        at = arrivals[index][0] if index < len(arrivals) else float("inf")
        deadline = buffer.deadline
        due = (
            max(clock(), deadline + pop_latency)
            if deadline is not None
            else float("inf")
        )
        when = min(at, due)
        if when > end:
            break
        clock.advance(max(0.0, when - clock()))
        if at <= due:
            _, size, seq, ident = arrivals[index]
            arrived.setdefault(seq, size)
            packet = AudioPacket(ident, seq, b"\x01" * size, received_at=clock())
            buffer.push(packet, clock())
            index += 1
        else:
            packet = buffer.pop(clock())
            if packet is not None:
                if packet.concealed:
                    if clock() < duration:
                        concealed += len(packet.data)
                else:
                    real += len(packet.data)
                    if last_real_at is not None and clock() < duration:
                        max_real_gap = max(max_real_gap, clock() - last_real_at)
                    last_real_at = clock()
        if clock() < duration:
            targets.append(buffer.target(clock()) * 1000)
            delays.append(buffer.delay * 1000)

    arrived_seconds = sum(arrived.values()) / 96_000
    real_seconds = real / 96_000
    result = {
        "arrived_seconds": arrived_seconds,
        "delivered_real_seconds": real_seconds,
        "concealed_seconds": concealed / 96_000,
        "discarded_though_arrived_seconds": arrived_seconds - real_seconds,
        "silence_pct_of_wall": 100 * concealed / 96_000 / duration,
        "underrun_count": float(buffer.underrun_count),
        "gap_count": float(buffer.gap_count),
        "stale_count": float(buffer.stale_count),
        "max_real_gap_ms": max_real_gap * 1000,
    }
    if include_paced:
        result["paced"] = float(buffer._paced_source)
    for name, series in (("target_ms", targets), ("delay_ms", delays)):
        result[f"{name}_max"] = max(series)
        result[f"{name}_median"] = statistics.median(series)
        result[f"{name}_final"] = series[-1]
    return result


def pairs(
    duration: float, rate: float, *, jitter: float = 0, skip: bool = False
) -> list[Arrival]:
    rng = random.Random(5673)
    rows: list[Arrival] = []
    for frame in range(int(duration * rate)):
        at = frame / rate + rng.uniform(0, jitter)
        for fragment, size in enumerate((1364, 556)):
            seq = frame * 2 + fragment
            if not skip or seq % 40 != 17:
                rows.append((at, size, seq & 0xFFFF, 0x80))
    return rows


def network(duration: float, mode: str) -> list[Arrival]:
    """A full-rate three-fragment 20 ms source with deterministic impairments."""
    rng = random.Random(5193)
    rows: list[Arrival] = []
    for frame in range(int(duration * 50)):
        sent = frame / 50
        if mode == "wifi":
            at = sent + rng.uniform(0, 0.040)
            if frame % 500 == 100:
                at += 0.150
        elif mode == "stall" and 2 <= sent < 2.3:
            at = 2.3
        else:
            at = sent
        # PCM mono has half the byte rate of the stereo simulator; these
        # lengths represent the same fragment durations and 20 ms total.
        for part, size in enumerate((682, 682, 556)):
            seq = frame * 3 + part
            arrival = at
            if mode == "retransmit" and seq % 1000 < 58:
                arrival += 0.1 + 0.2 * rng.random()
            rows.append((arrival, size, seq & 0xFFFF, 0x81 if part == 0 else 0x80))
    return rows


def slow_wifi(duration: float, *, spikes: bool) -> list[Arrival]:
    """Slow pairs with random jitter and optionally three Wi-Fi spikes."""
    rng = random.Random(5193)
    rows = pairs(duration, 41)
    impaired = []
    for index in range(0, len(rows), 2):
        frame = index // 2
        delay = rng.uniform(0, 0.040)
        if spikes and frame in (100, 510, 920):
            delay += 0.150
        impaired.extend(
            (at + delay, size, seq, ident)
            for at, size, seq, ident in rows[index : index + 2]
        )
    return impaired


def test_playout_arms() -> None:
    duration = 60.0
    fixture = Path(__file__).parent / "data" / "g7250_rx_arrivals_60s.json"
    trace = [tuple(row) for row in json.loads(fixture.read_text())]
    arms = {
        "R trace": trace,
        "A pairs": pairs(duration, 50),
        "A jitter": pairs(duration, 50, jitter=0.0045),
        "B 41": pairs(duration, 41),
        "B 87%": pairs(duration, 43.5),
        "C skipped": pairs(duration, 41, skip=True),
        "G slow wifi": slow_wifi(duration, spikes=True),
        "G jitter control": slow_wifi(duration, spikes=False),
        "D retransmit": network(duration, "retransmit"),
        "E clean": network(duration, "clean"),
        "E wifi": network(duration, "wifi"),
        "E stall": network(duration, "stall"),
    }
    results = {name: replay(rows, duration) for name, rows in arms.items()}
    late = pairs(duration, 50)
    # Seq 5500 is due at 55.120 s. Ingress beats the 4 ms delayed timer,
    # although it misses the nominal deadline by 3 ms. End the replay
    # before the later calm-time delay reduction can discard real media.
    _, size, seq, ident = late[5500]
    late[5500] = (55.123, size, seq, ident)
    results["L late at pop"] = replay(late, duration, pop_latency=0.004)
    print("\nLAN playout arms: seconds, silence percent, target/delay milliseconds")
    for name, values in results.items():
        print(name, " ".join(f"{key}={value:.3f}" for key, value in values.items()))

    for name in (
        "R trace",
        "B 41",
        "B 87%",
        "C skipped",
        "G slow wifi",
        "G jitter control",
    ):
        result = results[name]
        assert result["delivered_real_seconds"] >= 0.99 * result["arrived_seconds"], (
            name
        )
        shortfall = duration - result["arrived_seconds"]
        assert abs(result["concealed_seconds"] - shortfall) <= 0.02 * duration, name
        assert result["target_ms_final"] <= 150, name
        assert result["delay_ms_final"] <= 150, name
    wifi = results["G slow wifi"]
    assert wifi["target_ms_max"] >= 170
    jitter_median = results["G jitter control"]["target_ms_median"]
    assert wifi["target_ms_median"] >= jitter_median + 30
    for name in ("A pairs", "A jitter", "E clean"):
        assert results[name]["target_ms_max"] == 120, name
        assert results[name]["delay_ms_max"] == 120, name
        assert results[name]["delivered_real_seconds"] == duration, name
        assert results[name]["concealed_seconds"] == 0, name
    late_result = results["L late at pop"]
    assert late_result["delivered_real_seconds"] == duration
    assert late_result["concealed_seconds"] == 0
    assert late_result["stale_count"] == 0
    assert late_result["target_ms_max"] == 163
    assert results["E wifi"]["target_ms_max"] <= 216
    assert results["E wifi"]["concealed_seconds"] <= 0.08
    # Same as unfixed origin/main in this replay (85.79 ms); the live simulator measured 45-55 ms.
    assert results["E wifi"]["max_real_gap_ms"] <= 90
    assert 300 <= results["E stall"]["target_ms_max"] <= 350
    assert results["E stall"]["concealed_seconds"] <= 0.24
    retransmit = results["D retransmit"]
    assert retransmit["target_ms_max"] <= 229
    assert retransmit["concealed_seconds"] <= 0.074
    assert retransmit["delivered_real_seconds"] >= 0.99 * retransmit["arrived_seconds"]


def test_a_loop_that_always_wakes_late_loses_no_held_media() -> None:
    """MOR-6504: late by more than one and by several datagrams (5.8/14.2 ms)."""
    duration = 60.0
    for latency in (0.020, 0.050):
        full = replay(pairs(duration, 50), duration, pop_latency=latency)
        assert full["delivered_real_seconds"] == duration, latency
        assert full["concealed_seconds"] == 0, latency
        assert full["delay_ms_max"] == 120, latency
        slow = replay(
            pairs(duration, 41), duration, pop_latency=latency, include_paced=True
        )
        assert slow["paced"] == 1, latency
        assert slow["delivered_real_seconds"] >= 0.99 * slow["arrived_seconds"], latency
        assert slow["delay_ms_final"] <= 150, latency


def test_full_rate_grace_hold_lag_is_repaid() -> None:
    clock = ManualClock()
    buffer = _RxPlayoutBuffer(AudioCodec.PCM_1CH_16BIT, 48_000, clock)
    rate = 50
    interval = 12
    dips = range(interval, 9 * interval, interval)
    # Compare first fragments on clean ingress before the dips and after decay.
    after = dips[-1] + 35
    before_seq, after_seq = 2 * rate, 2 * rate * after
    lateness: dict[int, float] = {}
    targets: dict[int, float] = {}
    first_dip_peak = peak_target = 0.0

    for sent, size, seq, ident in pairs(after + 1, rate):
        # Pause ingress for 140 ms, then release the contiguous pairs in order.
        dip = int(sent) // interval * interval
        arrival = max(sent, dip + 0.140) if dip in dips else sent
        while (deadline := buffer.deadline) is not None and deadline < arrival:
            now = clock.advance(max(0.0, deadline - clock()))
            packet = buffer.pop(now)
            target = buffer.target(now)
            peak_target = max(peak_target, target)
            if now < dips[1]:
                first_dip_peak = peak_target
            if (
                packet is not None
                and not packet.concealed
                and packet.send_seq in (before_seq, after_seq)
            ):
                assert packet.received_at is not None
                lateness[packet.send_seq] = deadline - packet.received_at
                targets[packet.send_seq] = target
        clock.advance(arrival - clock())
        packet = AudioPacket(ident, seq, b"\x01" * size, received_at=arrival)
        buffer.push(packet, arrival)

    assert buffer.underrun_count > 0
    assert peak_target <= first_dip_peak
    assert targets[after_seq] == targets[before_seq] == 0.120
    assert abs(lateness[after_seq] - lateness[before_seq]) <= 0.010


def test_slow_source_rate_sweep() -> None:
    for pct in (40, 60, 80, 88, 91.5, 92, 93.5, 95, 98):
        result = replay(pairs(120.0, 50 * pct / 100), 120.0)
        assert result["delay_ms_final"] <= 150, pct
        underrun_limit = 120 if pct == 40 else 5
        assert result["underrun_count"] <= underrun_limit, pct
        assert result["silence_pct_of_wall"] <= 100 - pct + 3, pct
        assert result["discarded_though_arrived_seconds"] <= 1.0, pct


def test_full_rate_source_is_unchanged() -> None:
    result = replay(pairs(120.0, 50.0), 120.0)
    expected = {
        "arrived_seconds": 120.0,
        "delivered_real_seconds": 120.0,
        "concealed_seconds": 0.0,
        "discarded_though_arrived_seconds": 0.0,
        "silence_pct_of_wall": 0.0,
        "underrun_count": 1.0,
        # Silence units after the end, now as long as the lost fragments (MOR-6858).
        "gap_count": 49.0,
        "stale_count": 0.0,
        "max_real_gap_ms": 14.2083,
        "target_ms_max": 120.0,
        "target_ms_median": 120.0,
        "target_ms_final": 120.0,
        "delay_ms_max": 120.0,
        "delay_ms_median": 120.0,
        "delay_ms_final": 120.0,
    }
    assert {key: round(value, 4) for key, value in result.items()} == expected


def test_latency_steps_on_a_full_rate_source_are_not_paced() -> None:
    duration = 40.0
    rows = pairs(duration, 50.0)
    patterns = (
        [(10.0, 0.2), (11.5, 0.2)],
        [(10.0, 0.15), (11.0, 0.15)],
        [(10.0, 0.1), (12.0, 0.1)],
        [(10.0, 0.1), (12.0, 0.1), (14.0, 0.1)],
    )
    for steps in patterns:
        arrivals = [
            (at + sum(delay for start, delay in steps if start <= at), size, seq, ident)
            for at, size, seq, ident in rows
        ]
        assert replay(arrivals, duration, include_paced=True)["paced"] == 0.0, steps


def test_two_short_gaps_on_a_full_rate_source_are_not_paced() -> None:
    duration = 40.0
    arrivals = [
        row
        for row in pairs(duration, 50.0)
        if not (10.0 <= row[0] < 10.15 or 12.0 <= row[0] < 12.15)
    ]
    assert replay(arrivals, duration, include_paced=True)["paced"] == 0.0


def two_gaps(duration: float, kind: str, *, late_wakeups: bool) -> list[Arrival]:
    """Two 1.5 s gaps at 10 s and 20 s, then 90 ms ingress stalls every 10 s.

    ``paused``: the radio stops and resumes with the next sequence number.
    ``lost``: the numbers keep advancing but nothing arrives.
    ``held``: everything arrives in one burst when the gap ends.
    """
    rows: list[Arrival] = []
    for sent, size, seq, ident in pairs(duration, 50):
        at = sent
        for start in (10.0, 20.0):
            if kind == "paused" and at >= start:
                at += 1.5
            elif kind != "paused" and start <= sent < start + 1.5:
                at = start + 1.5 if kind == "held" else float("inf")
        if late_wakeups and at >= 30 and at % 10 < 0.090:
            at += 0.090 - at % 10
        rows.append((at, size, seq, ident))
    return rows


@pytest.mark.parametrize("late_wakeups", [False, True])
@pytest.mark.parametrize("kind", ["paused", "lost", "held"])
def test_playout_delay_recovers_after_two_gaps(kind: str, late_wakeups: bool) -> None:
    """MOR-6520: the delay leaves its cap although small excursions continue."""
    # Calm window plus the whole decay range, counted from the last gap end.
    recovery = _RX_CALM_WINDOW + (_RX_MAX_DELAY - _RX_MIN_DELAY) / _RX_DECAY_RATE
    result = replay(
        two_gaps(120.0, kind, late_wakeups=late_wakeups),
        21.5 + recovery + 1.0,
        pop_latency=0.020 if late_wakeups else 0.0,
    )
    print(kind, late_wakeups, result)
    # A 90 ms stall needs 130 ms; one datagram is at most 14.2 ms.
    limit = 130 + 14.3 if late_wakeups else 120
    assert result["delay_ms_final"] <= limit
    # Each gap costs at most its own length and one 14.2 ms datagram.
    assert result["discarded_though_arrived_seconds"] <= 3.0 + 2 * 0.0143


def test_playout_resumes_with_jitter_margin_after_a_pause() -> None:
    """MOR-6520: jitter below the floor costs nothing after a restart."""
    rng = random.Random(6520)
    calm = two_gaps(60.0, "paused", late_wakeups=False)
    jittered = [
        (at + rng.uniform(0, 0.060) if at > 23 else at, size, seq, ident)
        for at, size, seq, ident in calm
    ]
    result = replay(jittered, 60.0)
    assert result["delay_ms_max"] == 120
    assert (
        result["discarded_though_arrived_seconds"]
        == replay(calm, 60.0)["discarded_though_arrived_seconds"]
    )


def playout_trace(arrivals: list[Arrival]) -> list[tuple[float, float, float]]:
    """(time, delay, time the packet was held) for every real packet played.

    Overdue timers run between two datagrams that arrive together.
    """
    clock = ManualClock()
    buffer = _RxPlayoutBuffer(AudioCodec.PCM_1CH_16BIT, 48_000, clock)
    trace = []
    for at, size, seq, ident in arrivals:
        while (deadline := buffer.deadline) is not None and deadline < at:
            clock.advance(max(0.0, deadline - clock()))
            played = buffer.pop(clock())
            if played is not None and not played.concealed:
                assert played.received_at is not None
                trace.append((clock(), buffer.delay, clock() - played.received_at))
        clock.advance(max(0.0, at - clock()))
        packet = AudioPacket(ident, seq, b"\x01" * size, received_at=clock())
        buffer.push(packet, clock())
    return trace


@pytest.mark.parametrize("flagged", [False, True])
@pytest.mark.parametrize("gap", [0.3, 0.5, 1.0, 1.5])
@pytest.mark.parametrize("kind", ["paused", "lost", "held"])
def test_held_media_returns_to_the_floor_after_a_gap(
    kind: str, gap: float, flagged: bool
) -> None:
    """MOR-6520: the real latency recovers, not only the reported delay."""
    rows: list[Arrival] = []
    for sent, size, seq, ident in pairs(120.0, 50):
        at = sent
        if kind == "paused" and sent >= 5:
            at += gap
        elif 5 <= sent < 5 + gap:
            if kind == "lost":
                continue
            at = 5 + gap
        rows.append((at, size, seq, ident | (flagged and seq % 2 == 0)))
    trace = playout_trace(rows)
    # Calm window plus at most 1.06 s of surplus at the decay rate.
    settled = [row for row in trace if row[0] >= 5 + gap + _RX_CALM_WINDOW + 55]
    assert settled
    assert max(delay for _, delay, _ in settled) <= _RX_MIN_DELAY + 0.0143
    assert max(held for _, _, held in settled) <= _RX_MIN_DELAY + 2 * 0.0143
    assert min(held for _, _, held in settled) >= _RX_HEADROOM


def test_decay_waiting_for_an_older_excursion_is_not_saved_up() -> None:
    """MOR-6520: when a peak leaves the window the delay still falls slowly."""
    # 500 ms at 5 s, then 260 ms at 30 s: the decay reaches 300 ms before
    # 50 s and must wait there until 60 s.
    held = [
        (
            5.5 if 5 <= at < 5.5 else 30.26 if 30 <= at < 30.26 else at,
            size,
            seq,
            ident,
        )
        for at, size, seq, ident in pairs(80.0, 50)
    ]
    trace = playout_trace(held)
    waiting = [delay for at, delay, _ in trace if 52 <= at <= 59]
    assert min(waiting) == max(waiting) == pytest.approx(0.300, abs=0.020)
    after = {round(at): delay for at, delay, _ in trace}
    assert after[62] >= 0.300 - 3 * _RX_DECAY_RATE
    assert after[74] == pytest.approx(0.120, abs=0.015)


def test_latency_recovers_within_a_minute_of_a_recorded_stall() -> None:
    """MOR-6520: eight gaps of 135-601 ms in 2.4 s with no number missing.

    The fixture holds (arrival time, sequence number) of an IC-705 LAN stream
    around the stall, no audio and no address. A nominal stream follows it,
    with the 100 ms ingress gaps the same link shows between stalls.
    """
    fixture = Path(__file__).parent / "data" / "ic705_rx_stall_10s.json"
    recorded = json.loads(fixture.read_text())
    assert [seq for _, seq in recorded] == list(range(len(recorded)))
    rows = recorded + [
        (recorded[-1][0] + (seq // 2 - recorded[-1][1] // 2) / 50, seq)
        for seq in range(len(recorded), len(recorded) + 9000)
    ]
    arrivals: list[Arrival] = []
    for at, seq in rows:
        if at > 10 and at % 20 < 0.100:
            at += 0.100 - at % 20
        size, ident = (556, 0x80) if seq % 2 else (1364, 0x81)
        arrivals.append((at, size, seq, ident))
    gaps = [
        (after, after - before)
        for (before, *_), (after, *_) in zip(arrivals, arrivals[1:])
    ]
    stall_end = max(at for at, gap in gaps if gap > 0.120)
    trace = playout_trace(arrivals)
    assert max(held for _, _, held in trace) > 0.300
    recovered = [row for row in trace if row[0] >= stall_end + 60]
    # A 100 ms gap needs 140 ms; one 20 ms block may wait on top of that.
    assert max(delay for _, delay, _ in recovered) <= 0.140 + 0.0143
    assert max(held for _, _, held in recovered) <= 0.140 + 0.020 + 0.0143


_SHRINK_SINE_RATE = 48_000
_SHRINK_SINE_FREQ = 1012.5  # 20.25 cycles per 20 ms packet: a hard-cut join jumps
_SHRINK_SINE_STRIDE = _SHRINK_SINE_RATE // 50  # samples per 20 ms packet
_SHRINK_FADE_S = 0.003
_SHRINK_SCENARIO_S = 44.0
_SHRINK_LATE_SEQ = 50
_SHRINK_LATE_S = 0.250


def _sine_sample(index: int, *, peak: float) -> int:
    """One sample of the continuous test tone at a global sample index."""
    return round(
        peak * math.sin(2 * math.pi * _SHRINK_SINE_FREQ * index / _SHRINK_SINE_RATE)
    )


def _drive_shrink_scenario(
    codec: AudioCodec,
    encode: Callable[[int], bytes],
    *,
    sample_rate: int = _SHRINK_SINE_RATE,
) -> tuple[dict[int, bytes], list[tuple[int, bytes]], _RxPlayoutBuffer]:
    """Feed a continuous stream with one late packet, then calm traffic.

    Packet ``_SHRINK_LATE_SEQ`` arrives ``_SHRINK_LATE_S`` late to grow the
    delay; the calm traffic that follows shrinks it back to the floor.
    Returns pushed payloads by seq, delivered real payloads in playout
    order, and the buffer.
    """
    clock = ManualClock()
    buffer = _RxPlayoutBuffer(codec, sample_rate, clock)
    packet = 0.020
    arrivals = sorted(
        (seq * packet + (_SHRINK_LATE_S if seq == _SHRINK_LATE_SEQ else 0.0), seq)
        for seq in range(int(_SHRINK_SCENARIO_S / packet))
    )
    generated: dict[int, bytes] = {}
    delivered: list[tuple[int, bytes]] = []
    for at, seq in arrivals:
        while (deadline := buffer.deadline) is not None and deadline < at:
            clock.advance(max(0.0, deadline - clock()))
            played = buffer.pop(clock())
            if played is not None and not played.concealed:
                delivered.append((played.send_seq, played.data))
        clock.advance(max(0.0, at - clock()))
        payload = encode(seq)
        generated[seq] = payload
        buffer.push(AudioPacket(0x80, seq, payload, received_at=at), at)
    return generated, delivered, buffer


def _shrink_drops(delivered: list[tuple[int, bytes]]) -> list[tuple[int, int]]:
    """(previous seq, successor seq) for each one-packet drop but the stall gap."""
    return [
        (previous, seq)
        for (previous, _), (seq, _) in zip(delivered, delivered[1:])
        if seq - previous == 2 and previous + 1 != _SHRINK_LATE_SEQ
    ]


def _assert_channel_joins(
    flat: list[int], joins: list[int], heads: list[int], *, fade: int
) -> None:
    """Join steps stay within the channel's own largest step (MOR-6538).

    The faded head must also start exactly where the dropped head starts.
    """
    ordinary = max(
        abs(second - first)
        for index, (first, second) in enumerate(zip(flat, flat[1:]))
        if all(abs(index + 1 - join) > fade + 40 for join in joins)
    )
    limit = ordinary * 1.25 + 2  # fade interpolation plus sample quantization
    for join, head in zip(joins, heads):
        region = flat[join - 1 : join + fade]
        assert max(abs(b - a) for a, b in zip(region, region[1:])) <= limit
        assert flat[join] == head


@pytest.mark.parametrize(
    ("codec", "width", "channels", "peak", "silence"),
    [
        (AudioCodec.PCM_1CH_16BIT, 2, 1, 20000, 0),
        (AudioCodec.PCM_2CH_16BIT, 2, 2, 20000, 0),
        (AudioCodec.PCM_1CH_8BIT, 1, 1, 100, 128),
        (AudioCodec.PCM_2CH_8BIT, 1, 2, 100, 128),
    ],
)
def test_shrink_crossfades_a_dropped_pcm_packet(
    codec: AudioCodec, width: int, channels: int, peak: int, silence: int
) -> None:
    """MOR-6538: no step at a shrink join exceeds the tone's own largest step."""
    stride = _SHRINK_SINE_STRIDE

    def encode(seq: int) -> bytes:
        out = bytearray()
        for i in range(stride):
            frame = [silence + _sine_sample(seq * stride + i, peak=peak)]
            frame += [silence] * (channels - 1)
            out += struct.pack(f"<{channels}h", *frame) if width == 2 else bytes(frame)
        return bytes(out)

    def decode(payload: bytes) -> list[int]:
        if width == 2:
            return list(struct.unpack(f"<{len(payload) // 2}h", payload))
        return list(payload)

    generated, delivered, buffer = _drive_shrink_scenario(codec, encode)
    assert buffer.delay == pytest.approx(_RX_MIN_DELAY)
    decoded = {seq: decode(payload) for seq, payload in delivered}
    flats = [
        [value for seq, _ in delivered for value in decoded[seq][channel::channels]]
        for channel in range(channels)
    ]
    joins: list[int] = []
    heads: list[list[int]] = []
    offset = 0
    for (previous, _), (seq, _) in zip(delivered, delivered[1:]):
        offset += len(decoded[previous]) // channels
        if seq - previous == 2 and previous + 1 != _SHRINK_LATE_SEQ:
            joins.append(offset)
            heads.append(decode(generated[previous + 1])[:channels])
    assert len(joins) >= 5
    fade = round(_SHRINK_SINE_RATE * _SHRINK_FADE_S)
    for channel in range(channels):
        if channel > 0:
            assert all(value == silence for value in flats[channel])
            continue
        _assert_channel_joins(
            flats[channel], joins, [head[channel] for head in heads], fade=fade
        )


def test_shrink_crossfade_keeps_stereo_channels_separate() -> None:
    """MOR-6538: the fade mixes time, never the 16-bit stereo channels."""
    stride = _SHRINK_SINE_STRIDE

    def encode(seq: int) -> bytes:
        out = bytearray()
        for i in range(stride):
            index = seq * stride + i
            left = _sine_sample(index, peak=20000)
            right = round(
                20000
                * math.cos(2 * math.pi * _SHRINK_SINE_FREQ * index / _SHRINK_SINE_RATE)
            )
            out += struct.pack("<2h", left, right)
        return bytes(out)

    generated, delivered, buffer = _drive_shrink_scenario(
        AudioCodec.PCM_2CH_16BIT, encode
    )
    assert buffer.delay == pytest.approx(_RX_MIN_DELAY)
    decoded = {
        seq: list(struct.iter_unpack("<2h", payload)) for seq, payload in delivered
    }
    left = [sample for seq, _ in delivered for sample, _ in decoded[seq]]
    right = [sample for seq, _ in delivered for _, sample in decoded[seq]]
    joins: list[int] = []
    heads: list[tuple[int, int]] = []
    offset = 0
    for (previous, _), (seq, _) in zip(delivered, delivered[1:]):
        offset += len(decoded[previous])
        if seq - previous == 2 and previous + 1 != _SHRINK_LATE_SEQ:
            joins.append(offset)
            heads.append(struct.unpack_from("<2h", generated[previous + 1]))
    assert len(joins) >= 5
    fade = round(_SHRINK_SINE_RATE * _SHRINK_FADE_S)
    _assert_channel_joins(left, joins, [sample for sample, _ in heads], fade=fade)
    _assert_channel_joins(right, joins, [sample for _, sample in heads], fade=fade)


@pytest.mark.parametrize(
    ("codec", "rate", "encode"),
    [
        (
            AudioCodec.ULAW_1CH,
            8_000,
            lambda seq: bytes((seq + i) & 0xFF for i in range(160)),
        ),
        (
            AudioCodec.OPUS_1CH,
            48_000,
            lambda seq: b"\xf8" + bytes((seq + i) & 0xFF for i in range(9)),
        ),
    ],
)
def test_shrink_keeps_ulaw_and_opus_bytes_untouched(
    codec: AudioCodec, rate: int, encode: Callable[[int], bytes]
) -> None:
    """MOR-6538: u-law and Opus keep the hard cut — drops happen, bytes do not change."""
    generated, delivered, buffer = _drive_shrink_scenario(
        codec, encode, sample_rate=rate
    )
    assert buffer.delay == pytest.approx(_RX_MIN_DELAY)
    assert len(_shrink_drops(delivered)) >= 5
    assert all(payload == generated[seq] for seq, payload in delivered)


@pytest.mark.parametrize(
    ("codec", "width", "channels", "dropped_value", "successor_value"),
    [
        (AudioCodec.PCM_1CH_16BIT, 2, 1, 10000, -10000),
        (AudioCodec.PCM_2CH_16BIT, 2, 2, 10000, -10000),
        # Stereo 8-bit: with 2 bytes per frame the byte/frame mix-up
        # shortens the fade, while mono 8-bit (1 byte per frame) hides it.
        (AudioCodec.PCM_2CH_8BIT, 1, 2, 200, 50),
    ],
)
def test_shrink_crossfade_spans_about_3ms(
    codec: AudioCodec,
    width: int,
    channels: int,
    dropped_value: int,
    successor_value: int,
) -> None:
    """MOR-6538: the shrink crossfade spans ~3 ms whatever the frame size."""
    rate = 48_000
    stride = rate // 50  # one 20 ms packet worth of frames
    silence = 0 if width == 2 else 128

    def encode(value: int) -> bytes:
        out = bytearray()
        for _ in range(stride):
            if width == 2:
                out += struct.pack("<h", value)
                out += struct.pack("<h", silence) * (channels - 1)
            else:
                out.append(value)
                out += bytes((silence,)) * (channels - 1)
        return bytes(out)

    def channel_zero(payload: bytes) -> list[int]:
        if width == 2:
            return list(struct.unpack(f"<{len(payload) // 2}h", payload))[0::channels]
        return list(payload)[0::channels]

    buffer = _RxPlayoutBuffer(codec, rate, ManualClock())
    next_seq = 7
    dropped = encode(dropped_value)
    original = encode(successor_value)
    buffer._buffer[next_seq] = _RxDatagram(
        packet=AudioPacket(0x80, next_seq, original, received_at=0.0),
        duration=0.020,
        opus_plc=b"",
        reordered=False,
    )
    buffer._crossfade_successor(dropped, next_seq)
    faded = channel_zero(buffer._buffer[next_seq].packet.data)
    changed = 0
    for sample in faded:
        if sample != successor_value:
            changed += 1
        else:
            break
    fade_frames = changed + 1  # the full-weight tail frame equals the data
    assert fade_frames == round(rate * 0.003)
    assert fade_frames / rate == pytest.approx(0.003, abs=0.0005)

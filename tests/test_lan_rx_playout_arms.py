"""Deterministic arrival traces for LAN RX playout (Refs MOR-5673).

The G7250 fixture contains timestamps, payload lengths, sequence numbers and
identifiers only; no audio samples or network addresses are recorded.
"""

import json
import random
import statistics
from pathlib import Path

from rigplane.audio import AudioPacket
from rigplane.audio.lan_stream import _RxPlayoutBuffer
from rigplane.core.types import AudioCodec
from rigplane.testing.timing import ManualClock

# Arrival rows are (time, payload bytes, wire sequence, ident).
Arrival = tuple[float, int, int, int]


def replay(arrivals: list[Arrival], duration: float) -> dict[str, float]:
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
        at = arrivals[index][0] if index < len(arrivals) else float('inf')
        deadline = buffer.deadline
        due = max(clock(), deadline) if deadline is not None else float('inf')
        when = min(at, due)
        if when > end:
            break
        clock.advance(max(0.0, when - clock()))
        if at <= due:
            _, size, seq, ident = arrivals[index]
            arrived.setdefault(seq, size)
            packet = AudioPacket(ident, seq, b'\x01' * size, received_at=clock())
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
        'arrived_seconds': arrived_seconds,
        'delivered_real_seconds': real_seconds,
        'concealed_seconds': concealed / 96_000,
        'discarded_though_arrived_seconds': arrived_seconds - real_seconds,
        'silence_pct_of_wall': 100 * concealed / 96_000 / duration,
        'underrun_count': float(buffer.underrun_count),
        'gap_count': float(buffer.gap_count),
        'max_real_gap_ms': max_real_gap * 1000,
    }
    for name, series in (('target_ms', targets), ('delay_ms', delays)):
        result[f'{name}_max'] = max(series)
        result[f'{name}_median'] = statistics.median(series)
        result[f'{name}_final'] = series[-1]
    return result


def pairs(duration: float, rate: float, *, jitter: float = 0, skip: bool = False) -> list[Arrival]:
    rng = random.Random(5673)
    rows: list[Arrival] = []
    for frame in range(int(duration * rate)):
        at = frame / rate + rng.uniform(0, jitter)
        for fragment, size in enumerate((1364, 556)):
            seq = frame * 2 + fragment
            if not skip or seq % 40 != 17:
                rows.append((at, size, seq & 0xffff, 0x80))
    return rows


def network(duration: float, mode: str) -> list[Arrival]:
    """A full-rate three-fragment 20 ms source with deterministic impairments."""
    rng = random.Random(5193)
    rows: list[Arrival] = []
    for frame in range(int(duration * 50)):
        sent = frame / 50
        if mode == 'wifi':
            at = sent + rng.uniform(0, .040)
            if frame % 500 == 100:
                at += .150
        elif mode == 'stall' and 2 <= sent < 2.3:
            at = 2.3
        else:
            at = sent
        # PCM mono has half the byte rate of the stereo simulator; these
        # lengths represent the same fragment durations and 20 ms total.
        for part, size in enumerate((682, 682, 556)):
            seq = frame * 3 + part
            arrival = at
            if mode == 'retransmit' and seq % 1000 < 58:
                arrival += .1 + .2 * rng.random()
            rows.append((arrival, size, seq & 0xffff, 0x81 if part == 0 else 0x80))
    return rows


def slow_wifi(duration: float) -> list[Arrival]:
    """Slow pairs with Wi-Fi jitter and one spike, followed by a calm period."""
    rng = random.Random(5193)
    rows = pairs(duration, 41)
    impaired = []
    for index in range(0, len(rows), 2):
        frame = index // 2
        delay = rng.uniform(0, .040) + (.150 if frame == 410 else 0)
        impaired.extend((at + delay, size, seq, ident) for at, size, seq, ident in rows[index:index + 2])
    return impaired


def test_playout_arms() -> None:
    duration = 60.0
    fixture = Path(__file__).parent / 'data' / 'g7250_rx_arrivals_60s.json'
    trace = [tuple(row) for row in json.loads(fixture.read_text())]
    arms = {
        'R trace': trace,
        'A pairs': pairs(duration, 50),
        'A jitter': pairs(duration, 50, jitter=.0045),
        'B 41': pairs(duration, 41),
        'B 87%': pairs(duration, 43.5),
        'C skipped': pairs(duration, 41, skip=True),
        'G slow wifi': slow_wifi(duration),
        'D retransmit': network(duration, 'retransmit'),
        'E clean': network(duration, 'clean'),
        'E wifi': network(duration, 'wifi'),
        'E stall': network(duration, 'stall'),
    }
    results = {name: replay(rows, duration) for name, rows in arms.items()}
    print('\nLAN playout arms: seconds, silence percent, target/delay milliseconds')
    for name, values in results.items():
        print(name, ' '.join(f'{key}={value:.3f}' for key, value in values.items()))

    for name in ('R trace', 'B 41', 'B 87%', 'C skipped', 'G slow wifi'):
        result = results[name]
        assert result['delivered_real_seconds'] >= .99 * result['arrived_seconds'], name
        assert result['concealed_seconds'] <= duration - result['arrived_seconds'] + .02 * duration, name
        assert result['target_ms_final'] <= 150, name
        assert result['delay_ms_final'] <= 150, name
    assert results['G slow wifi']['target_ms_max'] > 130
    for name in ('A pairs', 'A jitter'):
        assert results[name]['target_ms_max'] <= 130, name
        assert results[name]['delivered_real_seconds'] >= 59.4, name
        assert results[name]['concealed_seconds'] <= .06, name
    assert results['E clean']['delay_ms_max'] <= 120
    assert results['E clean']['concealed_seconds'] <= .06
    assert results['E wifi']['target_ms_max'] <= 216
    assert results['E wifi']['concealed_seconds'] <= .08
    assert 45 <= results['E wifi']['max_real_gap_ms'] <= 55
    assert 300 <= results['E stall']['target_ms_max'] <= 350
    assert results['E stall']['concealed_seconds'] <= .24
    assert results['D retransmit']['target_ms_max'] <= 229
    assert results['D retransmit']['concealed_seconds'] <= .074
    assert results['D retransmit']['delivered_real_seconds'] >= .99 * results['D retransmit']['arrived_seconds']

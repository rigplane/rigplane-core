#!/usr/bin/env python3
"""Measure receive-only audio continuity with live Soapy RX or paced CF32 replay."""
import argparse
import asyncio
import ctypes as c
import datetime
import json
import math
import os
from pathlib import Path
import queue
import signal
import sys
import threading
import time

import numpy as np
import receipt
from b2_record import open_rx, close_rx
from rigplane.sdr.demod import Demodulator, MODES
from rigplane.sdr.iq_scope import IqFftScope
from rigplane.sdr.types import IqBlock

BLOCK = 0.02


def percentile(values, q):
    return float(np.percentile(values, q)) if values else None


class Replay:
    def __init__(self, path, rate, block, stop):
        size = Path(path).stat().st_size
        if not size or size % 8:
            raise ValueError('replay must contain whole, nonempty CF32 samples')
        self.file = open(path, 'rb')
        self.rate, self.block, self.stop = rate, block, stop
        self.deadline = time.monotonic()

    def read(self):
        chunks, remaining = [], self.block * 8
        while remaining:
            data = self.file.read(remaining)
            if not data:
                if self.file.tell() == 0:
                    raise RuntimeError('replay file became empty')
                self.file.seek(0)
                continue
            chunks.append(data)
            remaining -= len(data)
        self.deadline += self.block / self.rate
        if self.stop.wait(max(0, self.deadline - time.monotonic())):
            return None
        return np.frombuffer(b''.join(chunks), dtype='<c8').astype(np.complex64, copy=False)

    def close(self):
        self.file.close()


class Live:
    def __init__(self, args, block):
        self.state = {}
        try:
            fn, self.device, self.stream = open_rx(args.rate, args.centre, 'auto', None,
                                                    args.soapy_lib, self.state)
            v, i, z = c.c_void_p, c.c_int, c.c_size_t
            self.buf = (c.c_float * (block * 2))()
            self.buffers = (v * 1)(c.cast(self.buf, v))
            self.flags, self.when = i(), c.c_longlong()
            self.block = block
            self.read_fn = fn('readStream', i, [v, v, c.POINTER(v), z, c.POINTER(i),
                                                 c.POINTER(c.c_longlong), c.c_long])
        except BaseException:
            close_rx(self.state)
            raise

    def read(self):
        n = self.read_fn(self.device, self.stream, self.buffers, self.block,
                         c.byref(self.flags), c.byref(self.when), 1000000)
        if n <= 0:
            return n
        # Copy before the next read overwrites the ctypes buffer.
        return np.frombuffer(c.string_at(self.buf, n * 8), dtype=np.complex64)

    def close(self):
        close_rx(self.state)


def metrics(frames, events, start, end):
    """Simulate sink deadlines from run start + 200 ms using emission timestamps."""
    frames = [t for t in frames if t <= end]
    available = consumed = underruns = run = longest = 0
    deadline = start + 0.2
    while deadline <= end:
        while available < len(frames) and frames[available] <= deadline:
            available += 1
        if consumed < available:
            consumed += 1
            run = 0
        else:
            underruns += 1
            run += 1
            longest = max(longest, run)
        deadline += BLOCK

    def classify(left, right):
        observed = {kind for begin, finish, kind in events
                    if begin <= right and finish >= left}
        for kind in ('device_overflow', 'reader_gap', 'queue_drop', 'worker_stall', 'loop_lag'):
            if kind in observed:
                return kind
        return 'unknown'

    # Include startup and a missing final frame, so a complete stall is visible.
    boundaries = [start] + frames + [end]
    gaps = []
    wall_offset = time.time() - time.monotonic()
    for left, right in zip(boundaries, boundaries[1:]):
        if right < left:
            continue
        gaps.append((right - left, left, right))
    gaps.sort(reverse=True)
    top = [{'utc': datetime.datetime.fromtimestamp(right + wall_offset, datetime.timezone.utc).isoformat(),
            'ms': length * 1000, 'cause_class': classify(left, right)}
           for length, left, right in gaps[:5]]
    return frames, top, underruns, longest * 20


async def monitor(stop, start, duration, frames, overflows, lags, events):
    next_progress = start + 60
    while not stop.is_set():
        target = time.monotonic() + 0.01
        await asyncio.sleep(0.01)
        now = time.monotonic()
        lag = max(0.0, now - target)
        lags.append(lag * 1000)
        if lag > 2 * BLOCK:
            events.append((target, now, 'loop_lag'))
        if now >= next_progress:
            intervals = zip(frames, frames[1:])
            largest = max((b - a for a, b in intervals), default=0)
            print(f'elapsed={now-start:.0f}s frames={len(frames)} longest_gap={largest*1000:.1f}ms overflows={overflows[0]}', flush=True)
            next_progress += 60
        if now - start >= duration:
            stop.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--live', action='store_true')
    source.add_argument('--replay', metavar='FILE')
    parser.add_argument('--rate', type=int, required=True)
    parser.add_argument('--centre', type=int, default=10000000)
    parser.add_argument('--mode', type=str.upper, choices=sorted(MODES), default='USB')
    parser.add_argument('--offset', type=float, default=25000)
    parser.add_argument('--bandwidth', type=float)
    parser.add_argument('--minutes', type=float, default=30)
    parser.add_argument('--with-panorama', action='store_true')
    parser.add_argument('--soapy-lib')
    parser.add_argument('--out', required=True)
    receipt.argument(parser)
    args = parser.parse_args()
    paths = [Path(args.out).resolve(), Path(args.receipt).resolve()]
    if args.replay: paths.append(Path(args.replay).resolve())
    if len(set(paths)) != len(paths):
        parser.error('output, receipt and replay paths must be distinct')
    result = {'status': 'error', 'source': 'live' if args.live else 'replay',
              'rate': args.rate, 'centre': args.centre, 'mode': args.mode,
              'offset_hz': args.offset, 'with_panorama': args.with_panorama,
              'minutes_requested': args.minutes}
    stop = threading.Event()
    incoming = queue.Queue(maxsize=100)
    frames, events, lags, ticks, errors = [], [], [], [], []
    overflows, timeouts, drops, max_read_gap = [0], [0], [0], [0.0]
    panorama_frames = [0]
    source_obj = scope = reader = worker = None
    start = end = None
    cpu_start = time.process_time()
    previous_handler = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        if args.rate < 48000 or args.centre <= 0 or not math.isfinite(args.minutes) or args.minutes <= 0 or not math.isfinite(args.offset):
            raise ValueError('rate must be >= 48000, centre positive, minutes positive and offset finite')
        demod = Demodulator(args.rate, args.centre, args.offset, args.mode,
                            args.bandwidth if args.bandwidth is not None else MODES[args.mode].channel_bandwidth_hz)
        scope = IqFftScope() if args.with_panorama else None
        if scope is not None:
            def on_scope_frame(_frame):
                panorama_frames[0] += 1
            scope.on_frame(on_scope_frame)
        block = max(1, int(args.rate * BLOCK))
        source_obj = Live(args, block) if args.live else Replay(args.replay, args.rate, block, stop)
        load_start = os.getloadavg()
        start = time.monotonic()
        cpu_start = time.process_time()

        def read_loop():
            last = None
            overflow_pending = False
            try:
                while not stop.is_set():
                    samples = source_obj.read()
                    now = time.monotonic()
                    if samples is None:
                        break
                    if isinstance(samples, int):
                        if samples == -4:
                            overflows[0] += 1
                            overflow_pending = True
                            events.append((now, now, 'device_overflow'))
                            continue
                        if samples == -1:
                            timeouts[0] += 1
                            continue
                        raise RuntimeError(f'readStream failed: {samples}')
                    if last is not None:
                        gap = now - last
                        max_read_gap[0] = max(max_read_gap[0], gap)
                        if gap > 2 * BLOCK:
                            events.append((last, now, 'reader_gap'))
                    last = now
                    iq = IqBlock(samples, args.centre, args.rate, now - len(samples) / args.rate, overflow_pending)
                    overflow_pending = False
                    try:
                        incoming.put_nowait(iq)
                    except queue.Full:
                        drops[0] += 1
                        events.append((now, now, 'queue_drop'))
            except Exception as exc:
                errors.append(f'reader: {exc}')
                stop.set()

        def work_loop():
            try:
                while not stop.is_set():
                    try:
                        iq = incoming.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    tick = time.monotonic()
                    for frame in demod.process(iq):
                        if len(frame) != 960:
                            raise RuntimeError('demodulator emitted a non-20ms frame')
                        frames.append(time.monotonic())
                    if scope is not None:
                        scope.feed(iq)
                    done = time.monotonic()
                    ticks.append((done - tick) * 1000)
                    if done - tick > 2 * BLOCK:
                        events.append((tick, done, 'worker_stall'))
            except Exception as exc:
                errors.append(f'worker: {exc}')
                stop.set()

        reader = threading.Thread(target=read_loop, name='iq-reader')
        worker = threading.Thread(target=work_loop, name='dsp-worker')
        reader.start()
        worker.start()
        asyncio.run(monitor(stop, start, args.minutes * 60, frames, overflows, lags, events))
        end = time.monotonic()
        cpu_end = time.process_time()
        load_end = os.getloadavg()
        stop.set()
        reader.join()
        worker.join()
        source_obj.close()
        source_obj = None
        if scope is not None:
            result['panorama_queue_drops'] = scope.dropped_blocks
            result['panorama_frames'] = panorama_frames[0]
            scope.close()
            scope = None
            if not panorama_frames[0]: errors.append('panorama produced no frames')
        elapsed = end - start
        valid_frames, gaps, underruns, longest_underrun = metrics(frames, events, start, end)
        result.update(status='error' if errors or not valid_frames else 'ok',
                      seconds_elapsed=elapsed, overflow_count=overflows[0], timeout_count=timeouts[0],
                      max_read_gap_ms=max_read_gap[0] * 1000, consumer_queue_drops=drops[0],
                      frames_produced=len(valid_frames), frames_expected=elapsed / BLOCK,
                      longest_audio_gap_ms=gaps[0]['ms'] if gaps else None,
                      underrun_count=underruns, longest_underrun_ms=longest_underrun,
                      top_gaps=gaps, loop_lag_ms={'p50': percentile(lags, 50), 'p99': percentile(lags, 99), 'max': max(lags, default=None)},
                      worker_tick_ms={'p50': percentile(ticks, 50), 'p95': percentile(ticks, 95), 'max': max(ticks, default=None)},
                      process_cpu_percent_one_core=100 * (cpu_end - cpu_start) / elapsed,
                      host_load_average_start=load_start, host_load_average_end=load_end,
                      sink_prebuffer_ms=200, gap_definition='emission intervals including start and end boundaries',
                      interrupted=elapsed < args.minutes * 60 and not errors)
        if errors:
            result['error'] = '; '.join(errors)
        elif not valid_frames:
            result['error'] = 'no audio frames produced'
    except Exception as exc:
        result['error'] = str(exc)
    finally:
        stop.set()
        if reader is not None and reader.is_alive(): reader.join()
        if worker is not None and worker.is_alive(): worker.join()
        if source_obj is not None: source_obj.close()
        if scope is not None: scope.close()
        signal.signal(signal.SIGINT, previous_handler)
        try:
            Path(args.out).write_text(json.dumps(result, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        finally:
            receipt.append(args.receipt, result)
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result['status'] == 'ok' else 2


if __name__ == '__main__':
    sys.exit(main())

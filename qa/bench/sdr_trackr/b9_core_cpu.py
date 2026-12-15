#!/usr/bin/env python3
"""Compare the actual DemodCore cascade to C using its exact complex64 taps.

Build: cc -O2 -shared -fPIC b9_core.c -lm -o /tmp/trackr-core.dylib
The C implementation is an arithmetic reference, not optimized production DSP.
"""
import argparse
import ctypes as c
import json
from pathlib import Path
import time

import numpy as np
import receipt
from rigplane.sdr.demod import MODES
from rigplane.sdr.demod_core import DemodCore


class Stage(c.Structure):
    _fields_ = [('count', c.c_uint64), ('history', c.c_void_p),
                ('length', c.c_size_t), ('factor', c.c_uint)]


class CCore:
    def __init__(self, library, rate, offset, width):
        ref = DemodCore(rate, offset, width)
        self.output_rate_hz = ref.output_rate_hz
        self.rotation = ref._rotation
        self.lib = c.CDLL(str(Path(library).resolve()))
        self.func = self.lib.trackr_stage_process
        self.func.argtypes = [c.POINTER(Stage), c.c_void_p, c.c_size_t,
                              c.c_void_p, c.c_void_p, c.c_double]
        self.func.restype = c.c_size_t
        self.stages = []
        for source in (ref._filter, ref._second):
            if source is None:
                continue
            # _rev is the reversed complex64 array used by the actual numpy dot.
            taps = np.ascontiguousarray(source._rev[::-1])
            history = np.zeros(taps.size, dtype=np.complex64)
            state = Stage(0, history.ctypes.data, taps.size, source._factor)
            self.stages.append((state, taps, history))

    def process(self, samples):
        for index, (state, taps, _history) in enumerate(self.stages):
            out = np.empty((len(samples) + state.factor - 1) // state.factor + 1,
                           dtype=np.complex64)
            n = self.func(c.byref(state), samples.ctypes.data, len(samples),
                          out.ctypes.data, taps.ctypes.data,
                          self.rotation if index == 0 else 0.0)
            samples = out[:n]
        return samples


def width_for(mode, bandwidth):
    spec = MODES[mode]
    return bandwidth if spec.sideband else bandwidth / 2


def compare(iq, rate, offset, mode, bandwidth, library, block):
    width = width_for(mode, bandwidth)
    numpy_core = DemodCore(rate, offset, width)
    c_core = CCore(library, rate, offset, width)
    maximum = 0.0
    max_reference = 0.0
    matched = 0
    # Absolute plus relative tolerance permits float32 accumulation differences.
    atol, rtol = 2e-4, 2e-4
    for start in range(0, len(iq), block):
        samples = iq[start:start + block]
        a, b = numpy_core.process(samples), c_core.process(samples)
        if a.shape != b.shape:
            raise ValueError('C and numpy output lengths differ')
        if len(a):
            err = np.abs(a - b)
            maximum = max(maximum, float(np.max(err)))
            max_reference = max(max_reference, float(np.max(np.abs(a))))
            if not np.all(err <= atol + rtol * np.abs(a)):
                raise ValueError('C core mismatch: max absolute error %.9g (atol=%g, rtol=%g)' % (maximum, atol, rtol))
        matched += len(a)
    duration = len(iq) / rate
    times = {}
    for name in ('numpy-core', 'c-core'):
        runs = []
        for _ in range(3):
            core = (DemodCore(rate, offset, width) if name == 'numpy-core'
                    else CCore(library, rate, offset, width))
            count = 0
            begin = time.process_time()
            for start in range(0, len(iq), block):
                count += len(core.process(iq[start:start + block]))
            elapsed = time.process_time() - begin
            if count != matched:
                raise ValueError('timed output length differs from verified output')
            runs.append(elapsed)
        best = min(runs)
        times[name] = {'status': 'ok', 'scope': 'core only', 'cpu_seconds_runs': runs,
                       'cpu_seconds': best, 'cpu_percent_one_core': best / duration * 100,
                       'realtime_factor': best / duration, 'output_rate_hz': core.output_rate_hz,
                       'output_samples': count}
    return {'candidates': times, 'verification': {'status': 'pass',
            'max_abs_error': maximum, 'max_reference_abs': max_reference,
            'atol': atol, 'rtol': rtol, 'samples_compared': matched,
            'criterion': 'abs(c - numpy) <= atol + rtol * abs(numpy)'},
            'taps': 'complex64 DemodCore stage._rev reversed to forward order; same factors and zero initial history'}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--iq', required=True); p.add_argument('--rate', type=int, required=True)
    p.add_argument('--offset', type=float, required=True); p.add_argument('--mode', required=True, type=str.upper, choices=MODES)
    p.add_argument('--bandwidth', type=float); p.add_argument('--library', required=True)
    p.add_argument('--out', required=True); receipt.argument(p); a = p.parse_args()
    result = {'status': 'error'}
    try:
        size = Path(a.iq).stat().st_size
        if not size or size % 8 or a.rate < 48000:
            raise ValueError('invalid rate or nonempty CF32 input required')
        iq = np.fromfile(a.iq, dtype='<c8').astype(np.complex64, copy=False)
        bandwidth = a.bandwidth if a.bandwidth is not None else MODES[a.mode].channel_bandwidth_hz
        result = compare(iq, a.rate, a.offset, a.mode, bandwidth, a.library, max(1, round(a.rate * .02)))
        result.update(status='ok', input={'file': a.iq, 'rate': a.rate, 'offset': a.offset,
                      'mode': a.mode, 'bandwidth': bandwidth, 'samples': len(iq), 'signal_seconds': len(iq) / a.rate})
        text = json.dumps(result, indent=2, allow_nan=False)
        Path(a.out).write_text(text + '\n', encoding='utf-8'); print(text)
    except Exception as exc:
        result = {'status': 'error', 'error': str(exc)}
        raise
    finally:
        receipt.append(a.receipt, result)


if __name__ == '__main__':
    main()

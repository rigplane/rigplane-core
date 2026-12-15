#!/usr/bin/env python3
"""Measure streaming CPU; run with the Python 3.12 interpreter from --venv.

--all accepts a JSON array: [{"file": "capture.cf32", "rate": 2000000,
"centre": 10000000, "offset": 0, "modes": ["usb", "am"]}].
Optional per-job bandwidth overrides --bandwidth. RTF is CPU seconds per
signal second; below 1 is faster than real time on one core.
"""
import argparse
import ctypes as c
import ctypes.util
import importlib
import json
import math
from pathlib import Path
import sys
import time

import numpy as np
import receipt
from b9_core_cpu import compare, width_for
from rigplane.sdr.demod import Demodulator, MODES
from rigplane.sdr.demod_core import DemodCore
from rigplane.sdr.types import IqBlock


def stats(runs, duration):
    best = min(runs, key=lambda run: run['cpu_seconds'])
    return dict(best, cpu_seconds_runs=[r['cpu_seconds'] for r in runs],
                cpu_percent_one_core=100 * best['cpu_seconds'] / duration,
                realtime_factor=best['cpu_seconds'] / duration)


def measure_rigplane(iq, job, mode, bandwidth, block):
    duration = len(iq) / job['rate']
    runs = []
    for _ in range(3):
        demod = Demodulator(job['rate'], job['centre'], job['offset'], mode, bandwidth)
        count = 0
        start = time.process_time()
        for pos in range(0, len(iq), block):
            frames = demod.process(IqBlock(iq[pos:pos + block], job['centre'], job['rate'], pos / job['rate']))
            count += sum(frame.size for frame in frames)
        count += sum(frame.size for frame in demod.flush())
        elapsed = time.process_time() - start
        runs.append({'cpu_seconds': elapsed, 'output_rate_hz': demod.audio_rate_hz,
                     'output_samples': count, 'stage_cpu_seconds': dict(demod.cpu_seconds)})
    result = stats(runs, duration)
    result.update(status='ok', scope='full demodulator',
                  output_samples_note='Includes zero padding in the final 20 ms frame.',
                  stage_note='Stage timers are from the best whole-pipeline run; outer overhead is excluded from stages.')
    result['stage_cpu_percent_one_core'] = {k: v / duration * 100 for k, v in result['stage_cpu_seconds'].items()}
    return result


class LiquidCore:
    """Use liquid-dsp's C ABI exported by the installed Python wheel, if visible."""
    def __init__(self, rate, offset, target_rate):
        module = importlib.import_module('liquid')
        paths = []
        module_file = getattr(module, '__file__', None)
        if module_file:
            path = Path(module_file).resolve()
            paths.append(str(path))
            paths.extend(str(p) for p in path.parent.rglob('*.so'))
            paths.extend(str(p) for p in path.parent.rglob('*.dylib'))
        found = ctypes.util.find_library('liquid')
        if found:
            paths.append(found)
        required = ('nco_crcf_create', 'nco_crcf_destroy', 'nco_crcf_set_frequency',
                    'nco_crcf_mix_block_down', 'msresamp_crcf_create',
                    'msresamp_crcf_destroy', 'msresamp_crcf_execute')
        lib = None
        for path in dict.fromkeys(paths):
            try:
                candidate = c.CDLL(path)
                if all(hasattr(candidate, name) for name in required):
                    lib = candidate
                    break
            except OSError:
                pass
        if lib is None:
            raise RuntimeError('liquid wheel/library does not export the required nco_crcf and msresamp_crcf C ABI')
        self.lib = lib
        def signature(name, args, result):
            fn = getattr(lib, name); fn.argtypes = args; fn.restype = result
            return fn
        ptr, uint, flt = c.c_void_p, c.c_uint, c.c_float
        self.nco_create = signature('nco_crcf_create', [c.c_int], ptr)
        self.nco_destroy = signature('nco_crcf_destroy', [ptr], c.c_int)
        self.set_frequency = signature('nco_crcf_set_frequency', [ptr, flt], c.c_int)
        self.mix = signature('nco_crcf_mix_block_down', [ptr, ptr, ptr, uint], c.c_int)
        self.resamp_create = signature('msresamp_crcf_create', [flt, flt], ptr)
        self.resamp_destroy = signature('msresamp_crcf_destroy', [ptr], c.c_int)
        self.execute = signature('msresamp_crcf_execute', [ptr, ptr, uint, ptr, c.POINTER(uint)], c.c_int)
        self.nco = self.nco_create(0)  # LIQUID_NCO
        self.resamp = self.resamp_create(target_rate / rate, 60.0)
        if not self.nco or not self.resamp:
            self.close()
            raise RuntimeError('liquid failed to create NCO or resampler')
        if self.set_frequency(self.nco, 2 * math.pi * offset / rate) != 0:
            self.close()
            raise RuntimeError('liquid rejected NCO frequency')
        self.ratio = target_rate / rate
        self.output_rate_hz = target_rate

    def process(self, x):
        mixed = np.empty_like(x)
        # liquid's documented allocation bound includes internal buffered samples.
        out = np.empty(int(math.ceil(2 * self.ratio * len(x))) + 256, dtype=np.complex64)
        n = c.c_uint()
        if self.mix(self.nco, x.ctypes.data, mixed.ctypes.data, len(x)) != 0:
            raise RuntimeError('liquid NCO failed')
        if self.execute(self.resamp, mixed.ctypes.data, len(x), out.ctypes.data, c.byref(n)) != 0:
            raise RuntimeError('liquid resampler failed')
        if n.value > len(out):
            raise RuntimeError('liquid output length exceeded allocation')
        return out[:n.value]

    def close(self):
        if getattr(self, 'nco', None):
            self.nco_destroy(self.nco); self.nco = None
        if getattr(self, 'resamp', None):
            self.resamp_destroy(self.resamp); self.resamp = None


def measure_liquid(iq, job, mode, bandwidth, block):
    width = width_for(mode, bandwidth)
    target = DemodCore(job['rate'], job['offset'], width).output_rate_hz
    runs = []
    for _ in range(3):
        core = LiquidCore(job['rate'], job['offset'], target)
        try:
            count = 0
            start = time.process_time()
            for pos in range(0, len(iq), block):
                count += len(core.process(iq[pos:pos + block]))
            elapsed = time.process_time() - start
            if not count:
                raise RuntimeError('liquid produced no output')
            runs.append({'cpu_seconds': elapsed, 'output_rate_hz': target, 'output_samples': count})
        finally:
            core.close()
    result = stats(runs, len(iq) / job['rate'])
    result.update(status='partial: shift+decimate only', scope='liquid NCO + msresamp (60 dB)',
                  limitation='No mode filter, detector, AGC or audio; resampler response differs from RigPlane.')
    return result


def modes(value):
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list) or not value:
        raise ValueError('modes must be a nonempty list or comma-separated string')
    result = [str(m).strip().upper() for m in value]
    if any(m not in MODES for m in result):
        raise ValueError('unknown mode in ' + repr(value))
    return result


def table(results):
    print('file                  mode  candidate       CPU%    RTF     output Hz  samples  status')
    for row in results:
        for name, data in row.get('candidates', {}).items():
            cpu = data.get('cpu_percent_one_core')
            rtf = data.get('realtime_factor')
            print('%-21.21s %-5s %-15s %7s %7s %10s %8s  %s' % (
                Path(row['input']['file']).name, row['input']['mode'], name,
                '%.2f' % cpu if cpu is not None else '-', '%.3f' % rtf if rtf is not None else '-',
                str(data.get('output_rate_hz', '-')), str(data.get('output_samples', '-')), data['status']))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--iq'); p.add_argument('--rate', type=int); p.add_argument('--centre', type=int)
    p.add_argument('--offset', type=float); p.add_argument('--mode'); p.add_argument('--bandwidth', type=float)
    p.add_argument('--all', metavar='JOBS_JSON'); p.add_argument('--venv', required=True)
    p.add_argument('--library', help='compiled b9_core shared library; enables C-core comparison')
    p.add_argument('--out', required=True); p.add_argument('--table', action='store_true')
    receipt.argument(p); a = p.parse_args()
    result = {'status': 'error'}
    try:
        if Path(sys.prefix).resolve() != Path(a.venv).resolve():
            raise ValueError('run this script with --venv/bin/python (Python 3.12 with numpy and liquid)')
        if a.all:
            if any(v is not None for v in (a.iq, a.rate, a.centre, a.offset, a.mode)):
                raise ValueError('--all cannot be combined with individual job arguments')
            jobs = json.loads(Path(a.all).read_text(encoding='utf-8'))
            if not isinstance(jobs, list) or not jobs:
                raise ValueError('--all must contain a nonempty JSON array')
        else:
            if any(v is None for v in (a.iq, a.rate, a.centre, a.offset, a.mode)):
                raise ValueError('specify --iq, --rate, --centre, --offset and --mode')
            jobs = [{'file': a.iq, 'rate': a.rate, 'centre': a.centre, 'offset': a.offset, 'modes': a.mode}]
        rows = []
        for job in jobs:
            rate, centre, offset = job['rate'], job['centre'], job['offset']
            if isinstance(rate, bool) or not isinstance(rate, int) or rate < 48000 or isinstance(centre, bool) or not isinstance(centre, int) or not math.isfinite(offset):
                raise ValueError('rate and centre must be integer Hz; rate >= 48000 and offset finite')
            size = Path(job['file']).stat().st_size
            if not size or size % 8:
                raise ValueError('IQ must be nonempty whole little-endian complex float32 samples')
            iq = np.fromfile(job['file'], dtype='<c8').astype(np.complex64, copy=False)
            if len(iq) != size // 8:
                raise ValueError('capture changed or short read')
            block = max(1, round(rate * .02))
            for mode in modes(job['modes']):
                bandwidth = job.get('bandwidth', a.bandwidth)
                if bandwidth is None:
                    bandwidth = MODES[mode].channel_bandwidth_hz
                row = {'input': {'file': job['file'], 'rate': rate, 'centre': centre, 'offset': offset,
                                 'mode': mode, 'bandwidth': bandwidth, 'input_samples': len(iq),
                                 'signal_seconds': len(iq) / rate, 'block_samples': block}, 'candidates': {}}
                for name, fn in [('rigplane-numpy', lambda: measure_rigplane(iq, job, mode, bandwidth, block)),
                                 ('liquid', lambda: measure_liquid(iq, job, mode, bandwidth, block))]:
                    try:
                        row['candidates'][name] = fn()
                    except Exception as exc:
                        row['candidates'][name] = {'status': 'unavailable', 'reason': str(exc)}
                if a.library:
                    try:
                        comparison = compare(iq, rate, offset, mode, bandwidth, a.library, block)
                        row['candidates'].update(comparison['candidates'])
                        row['core_verification'] = comparison['verification']
                        row['core_taps'] = comparison['taps']
                    except Exception as exc:
                        row['candidates']['c-core'] = {'status': 'unavailable', 'reason': str(exc)}
                else:
                    row['candidates']['c-core'] = {'status': 'unavailable', 'reason': 'supply --library after building b9_core.c'}
                rows.append(row)
        result = {'status': 'ok' if all(r['candidates']['rigplane-numpy']['status'] == 'ok' for r in rows) else 'incomplete',
                  'measurement': {'clock': 'time.process_time (user + system)', 'runs': 3,
                                  'selection': 'minimum CPU time', 'realtime_factor': 'CPU seconds / signal seconds',
                                  'file_io': 'entire capture read into RAM before timing'}, 'results': rows}
        text = json.dumps(result, indent=2, allow_nan=False)
        Path(a.out).write_text(text + '\n', encoding='utf-8')
        if a.table or a.all:
            table(rows)
        else:
            print(text)
        if result['status'] != 'ok':
            return 2
        return 0
    except Exception as exc:
        result = {'status': 'error', 'error': str(exc)}
        raise
    finally:
        receipt.append(a.receipt, result)


if __name__ == '__main__':
    sys.exit(main())

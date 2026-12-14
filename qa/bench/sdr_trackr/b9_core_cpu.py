#!/usr/bin/env python3
# Build: cc -O2 -shared -fPIC b9_core.c -lm -o /tmp/trackr-core.dylib
# Run: python b9_core_cpu.py --iq capture.cf32 --rate 2000000 --offset 250000 --library /tmp/trackr-core.dylib --out b9.json
import argparse
import ctypes as c
import json
import math
from pathlib import Path
import statistics
import time
import numpy as np
import receipt

class State(c.Structure):
    _fields_ = [('phase',c.c_double),('samples',c.c_uint64),('re',c.c_double*33),('im',c.c_double*33)]

def main():
    p = argparse.ArgumentParser(description='Compare portable FIR decimation arithmetic')
    p.add_argument('--iq', required=True); p.add_argument('--rate', type=float, required=True)
    p.add_argument('--offset', type=float, required=True); p.add_argument('--library', required=True); p.add_argument('--out',required=True)
    receipt.argument(p); a = p.parse_args(); result = {'status':'error'}
    try:
        if a.rate < 48000 or abs(a.offset) >= a.rate / 2: raise ValueError('rate or offset is outside supported range')
        size = Path(a.iq).stat().st_size
        if not size or size % 8: raise ValueError('IQ must contain whole nonempty CF32 samples')
        iq = np.memmap(a.iq, dtype='<c8', mode='r'); dec = max(1, round(a.rate/48000))
        # Both implementations use these exact taps and initial zero history.
        t = np.arange(33,dtype=np.float64)-16
        taps = np.sinc(t/dec) * np.hamming(33); taps /= taps.sum(); taps = np.ascontiguousarray(taps)
        lib = c.CDLL(a.library); kernel = lib.trackr_core
        kernel.argtypes = [c.POINTER(State),c.c_void_p,c.c_size_t,c.c_void_p,c.c_void_p,c.c_uint,c.c_double]
        kernel.restype = c.c_size_t
        step = -2*math.pi*a.offset/a.rate; duration = len(iq)/a.rate
        def trial(kind, compare=False):
            state = State(); hist = np.zeros(32,dtype=np.complex128); phase = 0.; worst = 0.; start = time.process_time()
            for base in range(0,len(iq),32768):
                x = np.asarray(iq[base:base+32768],dtype=np.complex64)
                if kind == 'c' or compare:
                    out = np.empty((len(x)+dec-1)//dec+1,dtype=np.complex64)
                    n = kernel(c.byref(state),x.ctypes.data,len(x),out.ctypes.data,taps.ctypes.data,dec,step)
                    out = out[:n]
                if kind == 'numpy' or compare:
                    angles = phase + np.arange(len(x))*step
                    mixed = x.astype(np.complex128)*np.exp(1j*angles)
                    phase = math.fmod(phase + len(x)*step,2*math.pi)
                    combined = np.concatenate((hist,mixed)); hist = combined[-32:].copy()
                    filtered = np.convolve(combined,taps,mode='valid')
                    ref = filtered[(-base)%dec::dec].astype(np.complex64)
                    if compare and len(ref): worst = max(worst,float(np.max(np.abs(ref-out))))
            return time.process_time()-start, worst
        times = {k:[trial(k)[0]/duration for _ in range(3)] for k in ('numpy','c')}
        _, difference = trial('numpy',True)
        result = {'status':'reference_only','rate':a.rate,'offset':a.offset,'samples':len(iq),'output_rate':a.rate/dec,
                  'seconds_cpu_per_second':times,'median':{k:statistics.median(v) for k,v in times.items()},
                  'max_abs_error':difference,'filter_taps':33,
                  'limitation':'This is a paired NumPy/C reference kernel, not a measurement of RigPlane. The 33-tap filter is not validated for anti-alias performance at these decimation ratios.'}
        text = json.dumps(result,indent=2,allow_nan=False); Path(a.out).write_text(text+'\n',encoding='utf-8'); print(text)
    except BaseException as e:
        result = {'status':'error','error':str(e)}; raise
    finally: receipt.append(a.receipt,result)
if __name__ == '__main__': main()

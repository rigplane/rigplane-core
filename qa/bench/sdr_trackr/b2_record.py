#!/usr/bin/env python3
# Stream RX IQ to a mounted NAS: python b2_record.py --out-dir /Volumes/NAS/sdr-iq --seconds 30 --rate 2000000 --freq 10000000 --gain-mode auto --name wwv --metadata wwv.json
import argparse
import ctypes as c
import datetime
import glob
import hashlib
import json
import math
import os
from pathlib import Path
import re
import receipt


class Kwargs(c.Structure):
    _fields_ = [('size', c.c_size_t), ('keys', c.POINTER(c.c_char_p)),
                ('vals', c.POINTER(c.c_char_p))]


def open_rx(rate, freq, gain_mode, gain, soapy_lib, state):
    """Open the same RX stream for recording and continuous measurements.

    State is updated as resources are acquired so callers can always close it.
    """
    root = Path.home() / 'rigplane-sdr-test/RigPlane Pro TEST ONLY.app/Contents/Resources'
    libs = glob.glob(str(root / '**/libSoapySDR.0.9.dylib'), recursive=True)
    path = soapy_lib or (libs[0] if len(libs) == 1 else None)
    if not path: raise RuntimeError('Supply --soapy-lib; bundled library was not uniquely located')
    modules = glob.glob(str(root / '**/lib*SDRplay*.so'), recursive=True) + glob.glob(str(root / '**/lib*sdrplay*.so'), recursive=True)
    if modules: os.environ.setdefault('SOAPY_SDR_PLUGIN_PATH', os.path.dirname(modules[0]))
    lib = c.CDLL(path, mode=c.RTLD_GLOBAL)
    def fn(name, ret, args):
        f = getattr(lib, 'SoapySDRDevice_' + name); f.restype = ret; f.argtypes = args; return f
    state['fn'] = fn
    v, i, z, d = c.c_void_p, c.c_int, c.c_size_t, c.c_double
    device = fn('makeStrArgs', v, [c.c_char_p])(b'driver=sdrplay')
    if not device: raise RuntimeError('Unable to open SDRplay')
    state['device'] = device
    def check(code, action):
        if code != 0: raise RuntimeError(f'{action}: Soapy error {code}')
    check(fn('setSampleRate', i, [v,i,z,d])(device,1,0,rate), 'set rate')
    check(fn('setFrequency', i, [v,i,z,d,c.POINTER(Kwargs)])(device,1,0,freq,None), 'set frequency')
    check(fn('setGainMode', i, [v,i,z,c.c_bool])(device,1,0,gain_mode == 'auto'), 'set gain mode')
    if gain is not None: check(fn('setGain', i, [v,i,z,d])(device,1,0,gain), 'set gain')
    ch = (z * 1)(0)
    stream = fn('setupStream', v, [v,i,c.c_char_p,c.POINTER(z),z,c.POINTER(Kwargs)])(
        device,1,b'CF32',ch,1,None)
    if not stream:
        error = fn('lastError', c.c_char_p, [])()
        raise RuntimeError('setup stream: ' + (error.decode('utf-8', errors='replace') if error else 'unknown Soapy error'))
    state['stream'] = stream
    check(fn('activateStream', i, [v,v,i,c.c_longlong,z])(device,stream,0,0,0), 'activate stream')
    state['active'] = True
    return fn, device, stream


def close_rx(state):
    fn = state.get('fn'); device = state.get('device'); stream = state.get('stream')
    if device and stream:
        if state.get('active'): fn('deactivateStream', c.c_int, [c.c_void_p,c.c_void_p,c.c_int,c.c_longlong])(device,stream,0,0)
        fn('closeStream', c.c_int, [c.c_void_p,c.c_void_p])(device,stream)
    if device: fn('unmake', c.c_int, [c.c_void_p])(device)


def main():
    p = argparse.ArgumentParser(description='Stream CF32 RX samples to an output directory')
    p.add_argument('--seconds', type=float, required=True); p.add_argument('--rate', type=float, required=True)
    p.add_argument('--freq', type=float, required=True); p.add_argument('--gain-mode', choices=['auto', 'manual'], required=True)
    p.add_argument('--gain', type=float); p.add_argument('--name', required=True); p.add_argument('--metadata', required=True)
    p.add_argument('--out-dir', required=True, help='mounted NAS directory for IQ recordings')
    p.add_argument('--allow-local', action='store_true', help='allow a relative or home-directory output path')
    p.add_argument('--soapy-lib'); p.add_argument('--dry-run', action='store_true'); receipt.argument(p); a = p.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9_-]+', a.name): p.error('--name must contain only letters, digits, underscore or hyphen')
    if any(not math.isfinite(x) or x <= 0 for x in (a.rate, a.freq, a.seconds)): p.error('rate, freq and seconds must be finite and positive')
    if not math.isfinite(a.seconds * a.rate) or a.seconds * a.rate < 1: p.error('duration and rate must specify at least one sample')
    if a.gain is not None and not math.isfinite(a.gain): p.error('gain must be finite')
    if (a.gain_mode == 'manual') != (a.gain is not None): p.error('manual mode requires --gain; auto forbids it')
    requested_dir = Path(a.out_dir).expanduser()
    out_dir = requested_dir.resolve()
    home = Path.home().resolve()
    if not a.allow_local and (not requested_dir.is_absolute() or out_dir == home or home in out_dir.parents):
        p.error('--out-dir must be absolute and outside the home directory unless --allow-local is given')
    output = out_dir / (a.name + '.cf32')
    if output.is_symlink():
        p.error('IQ output must not be a symbolic link')
    if output.resolve() == Path(a.metadata).expanduser().resolve() or output.resolve() == Path(a.receipt).expanduser().resolve():
        p.error('IQ output, metadata and receipt paths must be distinct')
    print('IQ output: ' + str(output), flush=True)
    plan = {'file': str(output), 'rate': a.rate, 'centre': a.freq, 'gain_mode': a.gain_mode, 'gain_db': a.gain, 'seconds': a.seconds}
    result = {'status': 'dry-run', **plan}
    if a.dry_run:
        print(json.dumps(result, indent=2)); receipt.append(a.receipt, result); return
    state = {}
    count = overflow = timeouts = size = 0; digest = hashlib.sha256()
    result = {'status': 'error', **plan}
    try:
        fn, device, stream = open_rx(a.rate, a.freq, a.gain_mode, a.gain, a.soapy_lib, state)
        v, i, z = c.c_void_p, c.c_int, c.c_size_t
        result['start_time'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        target = int(a.seconds * a.rate); block = max(1, int(a.rate * .02)); buf = (c.c_float * (block * 2))()
        buffers = (v * 1)(c.cast(buf, v)); flags = i(); when = c.c_longlong()
        read = fn('readStream', i, [v,v,c.POINTER(v),z,c.POINTER(i),c.POINTER(c.c_longlong),c.c_long])
        with output.open('wb') as iq_file:
            while count < target:
                n = read(device,stream,buffers,min(block,target-count),c.byref(flags),c.byref(when),1000000)
                if n == -1:
                    timeouts += 1; print(f'RX timeout: {timeouts}', flush=True); continue
                if n == -4:
                    overflow += 1; print(f'RX overflow: {overflow}', flush=True); continue
                if n <= 0: raise RuntimeError(f'readStream failed: {n}')
                chunk = c.string_at(buf, n * 8)
                iq_file.write(chunk); digest.update(chunk); count += n; size += len(chunk)
        result['status'] = 'ok'
    except BaseException as e:
        result['error'] = str(e); raise
    finally:
        close_rx(state)
        result.update(sample_count=count, overflow_count=overflow, timeout_count=timeouts, bytes=size, sha256=digest.hexdigest())
        Path(a.metadata).write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
        receipt.append(a.receipt, result)
    print(json.dumps(result, indent=2))
if __name__ == '__main__': main()

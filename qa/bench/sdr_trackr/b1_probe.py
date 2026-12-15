#!/usr/bin/env python3
# Probe RX channel 0: python b1_probe.py --out probe.json [--soapy-lib PATH]
import argparse
import ctypes as c
import glob
import json
import os
from pathlib import Path
import receipt

class Range(c.Structure):
    _fields_ = [("minimum", c.c_double), ("maximum", c.c_double), ("step", c.c_double)]
class Kwargs(c.Structure):
    _fields_ = [("size", c.c_size_t), ("keys", c.POINTER(c.c_char_p)), ("vals", c.POINTER(c.c_char_p))]
class Info(c.Structure):
    _fields_ = [("key", c.c_char_p), ("value", c.c_char_p), ("name", c.c_char_p),
                ("description", c.c_char_p), ("units", c.c_char_p), ("type", c.c_int),
                ("range", Range), ("numOptions", c.c_size_t),
                ("options", c.POINTER(c.c_char_p)), ("optionNames", c.POINTER(c.c_char_p))]
def string(x):
    return x.decode("utf-8", "replace") if x else ""
def rng(x):
    return {"min": x.minimum, "max": x.maximum, "step": x.step}
def main():
    p = argparse.ArgumentParser(description="Inspect an SDRplay RX device")
    p.add_argument("--out", required=True)
    p.add_argument("--soapy-lib", help="path to libSoapySDR.0.9.dylib")
    receipt.argument(p); a = p.parse_args()
    result = {"status": "error"}
    try:
        root = Path.home() / 'rigplane-sdr-test/RigPlane Pro TEST ONLY.app/Contents/Resources'
        libs = glob.glob(str(root / '**/libSoapySDR.0.9.dylib'), recursive=True)
        path = a.soapy_lib or (libs[0] if len(libs) == 1 else None)
        if not path: raise RuntimeError("Supply --soapy-lib; could not uniquely locate the bundled library")
        modules = glob.glob(str(root / '**/lib*SDRplay*.so'), recursive=True) + glob.glob(str(root / '**/lib*sdrplay*.so'), recursive=True)
        if modules: os.environ.setdefault("SOAPY_SDR_PLUGIN_PATH", os.path.dirname(modules[0]))
        lib = c.CDLL(path, mode=c.RTLD_GLOBAL)
        def fn(name, ret, args):
            f = getattr(lib, 'SoapySDR' + name); f.restype = ret; f.argtypes = args; return f
        ptr, sz, integer = c.c_void_p, c.c_size_t, c.c_int
        make = fn('Device_makeStrArgs', ptr, [c.c_char_p]); unmake = fn('Device_unmake', integer, [ptr])
        free = fn('_free', None, [ptr]); strings_clear = fn('Strings_clear', None, [c.POINTER(c.POINTER(c.c_char_p)), sz])
        device = make(b'driver=sdrplay')
        if not device: raise RuntimeError('SoapySDRDevice_makeStrArgs failed')
        try:
            data = {}
            for field, method in [('driver_key', 'getDriverKey'), ('hardware_key', 'getHardwareKey')]:
                v = fn('Device_'+method, ptr, [ptr])(device)
                try: data[field] = string(c.cast(v, c.c_char_p).value)
                finally: free(v)
            hw = fn('Device_getHardwareInfo', Kwargs, [ptr])(device)
            try: data['hardware_info'] = {string(hw.keys[i]): string(hw.vals[i]) for i in range(hw.size)}
            finally: fn('Kwargs_clear', None, [c.POINTER(Kwargs)])(c.byref(hw))
            def array(method, typ, convert, clear=None):
                n = sz(); f = fn('Device_'+method, c.POINTER(typ), [ptr, integer, sz, c.POINTER(sz)])
                values = f(device, 1, 0, c.byref(n))
                try: return [convert(values[i]) for i in range(n.value)]
                finally:
                    if values: (clear(c.byref(values), n.value) if clear else free(values))
            data['antennas'] = array('listAntennas', c.c_char_p, string, strings_clear)
            data['bandwidths'] = array('listBandwidths', c.c_double, float)
            data['sample_rates'] = array('listSampleRates', c.c_double, float)
            data['sample_rate_ranges'] = array('getSampleRateRange', Range, rng)
            data['frequency_ranges'] = array('getFrequencyRange', Range, rng)
            gains = array('listGains', c.c_char_p, string, strings_clear)
            getrange = fn('Device_getGainElementRange', Range, [ptr, integer, sz, c.c_char_p])
            data['gains'] = [{'name': x, 'range': rng(getrange(device, 1, 0, x.encode()))} for x in gains]
            data['gain_mode_supported'] = bool(fn('Device_hasGainMode', c.c_bool, [ptr, integer, sz])(device, 1, 0))
            data['gain_mode'] = bool(fn('Device_getGainMode', c.c_bool, [ptr, integer, sz])(device, 1, 0))
            n = sz(); infos = fn('Device_getSettingInfo', c.POINTER(Info), [ptr, c.POINTER(sz)])(device, c.byref(n))
            try:
                data['settings'] = [{'key': string(i.key), 'name': string(i.name), 'description': string(i.description),
                                     'type': i.type, 'default': string(i.value), 'range': rng(i.range),
                                     'options': [string(i.options[j]) for j in range(i.numOptions)],
                                     'option_names': [string(i.optionNames[j]) if i.optionNames else '' for j in range(i.numOptions)]}
                                    for i in (infos[k] for k in range(n.value))]
            finally:
                if infos: fn('ArgInfoList_clear', None, [c.POINTER(Info), sz])(infos, n.value)
            result = {'status': 'ok', **data}
            text = json.dumps(result, indent=2, allow_nan=False)
            Path(a.out).write_text(text + '\n', encoding='utf-8'); print(text)
        finally: unmake(device)
    except BaseException as e:
        result = {'status': 'error', 'error': str(e)}; raise
    finally: receipt.append(a.receipt, result)
if __name__ == '__main__': main()

#!/usr/bin/env python3
# Compare demodulators: python b3_cpu.py --iq capture.cf32 --rate 2000000 --centre 10000000 --offset 0 --mode am --bandwidth 6000 --venv /path/to/venv --out b3.json
import argparse
import json
from pathlib import Path
import subprocess
import sys
import receipt

def main():
    p = argparse.ArgumentParser(description='Measure demodulator CPU using the tool JSON contract')
    p.add_argument('--iq', required=True); p.add_argument('--rate', type=float, required=True)
    p.add_argument('--centre', type=float, required=True); p.add_argument('--offset', type=float, required=True)
    p.add_argument('--mode', required=True); p.add_argument('--bandwidth', type=float, required=True)
    p.add_argument('--venv', required=True); p.add_argument('--out', required=True); receipt.argument(p); a = p.parse_args()
    result = {'status':'incomplete', 'candidates':{}}
    try:
        if a.rate <= 0 or a.bandwidth <= 0: raise ValueError('rate and bandwidth must be positive')
        size = Path(a.iq).stat().st_size
        if not size or size % 8: raise ValueError('IQ must contain whole nonempty CF32 samples')
        result['signal_seconds'] = size / 8 / a.rate
        # The R2 tool's callable/CLI and per-stage timing schema are not defined on this tree.
        result['candidates']['rigplane'] = {'status':'unavailable', 'reason':'rigplane.sdr.demod_tool and its timing contract are not present; no CPU stage timings can be inferred.'}
        py = str(Path(a.venv) / 'bin/python')
        probe = "import importlib,json; m=importlib.import_module('liquid'); print(json.dumps({n:[x for x in dir(getattr(m,n)) if 'block' in x.lower() or 'array' in x.lower()] for n in dir(m) if 'ampmodem' in n.lower() or 'freqdem' in n.lower()}))"
        run = subprocess.run([py, '-c', probe], capture_output=True, text=True)
        if run.returncode:
            result['candidates']['liquid'] = {'status':'unavailable','reason':run.stderr.strip()}
        else:
            methods = json.loads(run.stdout)
            result['candidates']['liquid'] = {'status':'unavailable', 'block_methods':methods,
                'reason':'No verified block demodulator call and matching filter-bandwidth contract; no timings fabricated.'}
        result['input'] = {'file':a.iq,'rate':a.rate,'centre':a.centre,'offset':a.offset,'mode':a.mode,'bandwidth':a.bandwidth}
        print(json.dumps(result, indent=2)); Path(a.out).write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    except BaseException as e:
        result['error'] = str(e); raise
    finally: receipt.append(a.receipt, result)
    return 2
if __name__ == '__main__': sys.exit(main())

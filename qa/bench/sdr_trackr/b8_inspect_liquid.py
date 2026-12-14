#!/usr/bin/env python3
# Inspect an installed wheel: python b8_inspect_liquid.py --venv /path/to/venv --out liquid.json
import argparse
import importlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import receipt

def inspect(module, dist):
    m = importlib.import_module(module)
    d = metadata.distribution(dist)
    package = Path(m.__file__).resolve()
    root = package.parent
    libs = sorted(str(p) for p in root.rglob('*') if p.is_file() and (p.suffix in ('.so', '.dylib', '.dll') or '.so.' in p.name))
    linkage = {}
    for path in libs:
        if sys.platform == 'darwin':
            r = subprocess.run(['otool', '-L', path], capture_output=True, text=True, check=False)
            linkage[path] = {'returncode': r.returncode, 'output': r.stdout + r.stderr}
        else: linkage[path] = {'hint': 'Run auditwheel show /path/to/original.whl; auditwheel requires a wheel, not an installed library.'}
    names = [n for n in dir(m) if any(k in n.lower() for k in ('ampmodem','freqdem','agc','firfilt','resamp','nco','msresamp'))]
    nested = {name: [n for n in dir(getattr(m, name)) if not n.startswith('_')] for name in names}
    block = sorted({name + '.' + x for name, members in nested.items() for x in members if 'block' in x.lower() or 'array' in x.lower()})
    block += [n for n in names if 'block' in n.lower() or 'array' in n.lower()]
    joined = ' '.join(libs) + ' ' + json.dumps(linkage)
    return {'status':'ok', 'name':d.metadata.get('Name'), 'version':d.version, 'license':d.metadata.get('License'),
            'classifiers':d.metadata.get_all('Classifier', []), 'package':str(package), 'shared_libraries':libs,
            'linkage':linkage, 'fftw_name_present': 'fftw' in joined.lower(), 'fec_name_present':'fec' in joined.lower(),
            'filtered_module_names':names, 'filtered_member_names':nested, 'block_array_names':block,
            'block_array_call_exists':bool(block), 'note':'Name matching does not prove a callable signature or the absence of statically linked code.'}

def main():
    p = argparse.ArgumentParser(description='Inspect liquid wheel inside its venv')
    p.add_argument('--venv', required=True); p.add_argument('--module', default='liquid'); p.add_argument('--distribution', default='liquid-dsp')
    p.add_argument('--out', required=True); p.add_argument('--internal', action='store_true', help=argparse.SUPPRESS)
    receipt.argument(p); a = p.parse_args()
    if a.internal:
        print(json.dumps(inspect(a.module, a.distribution))); return
    result = {'status':'error'}
    try:
        python = Path(a.venv) / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        r = subprocess.run([str(python), str(Path(__file__).resolve()), '--internal', '--venv', a.venv,
                            '--module', a.module, '--distribution', a.distribution, '--out', a.out], capture_output=True, text=True)
        if r.returncode: raise RuntimeError(r.stderr.strip() or f'venv interpreter exited {r.returncode}')
        result = json.loads(r.stdout); result['venv'] = str(python)
        output = json.dumps(result, indent=2); Path(a.out).write_text(output+'\n', encoding='utf-8'); print(output)
    except BaseException as e:
        result = {'status':'error', 'error':str(e)}; raise
    finally: receipt.append(a.receipt, result)
if __name__ == '__main__': main()

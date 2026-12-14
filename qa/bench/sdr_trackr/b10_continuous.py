#!/usr/bin/env python3
# Continuous receiver: python b10_continuous.py --minutes 30 [--replay capture.cf32] --out b10.json
import argparse
import json
from pathlib import Path
import sys
import receipt

def main():
    p = argparse.ArgumentParser(description='Continuous audio pipeline gap measurement')
    p.add_argument('--minutes',type=float,default=30); p.add_argument('--replay')
    p.add_argument('--out',required=True); receipt.argument(p); a = p.parse_args()
    result = {'status':'unavailable', 'source': 'replay' if a.replay else 'live', 'minutes':a.minutes,
              'longest_audio_gap_ms':None, 'gap_time':None, 'cause_class':None,
              'overflow_count':None, 'max_event_loop_lag_ms':None,
              'reason':'Receiver audio pipeline and timestamped output/counter contract are not present in this worktree; no continuous measurement was run.'}
    try:
        if a.minutes <= 0: raise ValueError('--minutes must be positive')
        if a.replay and not Path(a.replay).is_file(): raise FileNotFoundError(a.replay)
        result['replay'] = a.replay
        text = json.dumps(result,indent=2); Path(a.out).write_text(text+'\n',encoding='utf-8'); print(text)
    except BaseException as e:
        result['error'] = str(e); raise
    finally: receipt.append(a.receipt,result)
    return 2
if __name__ == '__main__': sys.exit(main())

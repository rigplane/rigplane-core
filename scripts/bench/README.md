# Bench scripts

- `audio_zoom_captures.py` captures comparable audio FFT images and timing data from synthetic audio.
- `bench-lock.sh` acquires or releases a per-radio bench lock.
- `guard.sh` checks bench commands for TX and tuner options and catches the macOS SSH trap below.
- `ic7610_lan_simulator.py` starts a loopback IC-7610 LAN simulator for the nightly bench workflow.
- `night_diff.py` compares nightly validation artifacts and reports regressions.
- `test_bench_shell.sh` tests the guard and lock. Run it with `bash scripts/bench/test_bench_shell.sh`.
- `test_night_diff.py` tests the nightly validation comparison.

## macOS Local Network access after SSH disconnects

On a bench Mac running macOS 27, a radio server or UDP relay started over SSH
with `nohup ... &` can keep running but lose LAN access the same second the SSH
session ends. It looks exactly like a silent radio. All radio ports stop at
once, ping to the radio is dead, and ping to the default gateway still works.
The same failure was observed without a radio: a ping to another LAN host got
every reply during the live SSH session and stopped getting replies when the
session ended.

macOS Local Network privacy blocks LAN access for the process after the SSH
session closes. Keep the SSH session open for the whole run, or start the
command from a local terminal on that Mac.

The check applies only to commands started through `guard.sh run`. On macOS
over SSH, it catches `nohup` by detecting inherited ignored SIGHUP. Other ways
of detaching can go undetected.

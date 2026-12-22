---
description: Troubleshooting RigPlane radio control — discovery timeouts, authentication failures, audio dropouts, USB serial issues, and Web UI connection problems.
---

# Troubleshooting

## Connection Issues

### "Radio did not respond to discovery"

**Symptom:** `TimeoutError: Radio did not respond to discovery after 10 attempts`

**Causes:**

1. **Wrong IP address** — verify your radio's IP in its network settings menu
2. **Radio not on network** — ensure the radio is powered on and connected to your LAN
3. **Firewall blocking UDP** — allow UDP ports 50001–50003
4. **Different subnet** — the client and radio must be on the same subnet (or have routing configured)
5. **Network Control disabled** — enable **Network Control** in your radio's network settings (IC-7610: Menu → Set → Network → Network Control)
6. **Previous LAN session still held** — after a disconnect or crash, an Icom radio may keep its previous session and ignore discovery or reject a new login. This can last up to about 90 seconds after a normal stop and several minutes after a crash. Reconnect or wait for the radio to release it. During startup retry cooldowns, the UI shows: “The radio is still releasing its previous session. Retrying in N s.” Silence can also have any of the causes above.

**Debug:**

```bash
# Can you reach the radio?
ping 192.168.1.100

# Is the port open?
nc -u -z 192.168.1.100 50001

# Try discovery
rigplane discover
```

### "Authentication failed"

**Symptom:** `AuthenticationError: Authentication failed (error=0xFEFFFFFF)`

**Causes:**

1. **Wrong username/password** — check your radio's Network User settings
2. **Too many connections** — the radio supports limited concurrent connections. Disconnect other clients (RS-BA1, wfview, etc.)
3. **Account disabled** — ensure the network user account is enabled

### "CI-V response timed out"

**Symptom:** `TimeoutError: CI-V response timed out`

**Causes:**

1. **CI-V port negotiation failed** — this usually means the conninfo exchange didn't complete properly
2. **Radio busy** — another application may be holding the CI-V stream
3. **Network congestion** — try increasing the timeout
4. **Command pacing too aggressive for current link/rig state** — increase `ICOM_CIV_MIN_INTERVAL_MS` (e.g., 50-80) for LAN, or `ICOM_SERIAL_CIV_MIN_INTERVAL_MS` for serial backend

**Debug:**

```python
import logging
from rigplane import create_radio, LanBackendConfig

logging.basicConfig(level=logging.DEBUG)

# This will show the full handshake sequence
config = LanBackendConfig(host="192.168.1.100", username="u", password="p", model="IC-7610")
async with create_radio(config) as radio:
    freq = await radio.get_freq()
```

Look for:
- `Status: civ_port=50002` — confirms port negotiation succeeded
- `CI-V port not in status, using default` — port negotiation failed, likely a GUID issue

### "Scope over serial requires baudrate >= 115200"

**Symptom:** below 115200 baud, `enable_scope()` and
`capture_scope_frame()` hit the serial scope guardrail. The IC-7610
raises `CommandError: Scope over serial requires baudrate >= 115200`.
Models using the shared Icom serial guardrail raise
`ConnectionError: Scope unavailable at <baud> baud (minimum 115200)`.

**Cause:** Scope/waterfall CI-V traffic over serial is high-rate; low baud can starve
regular command responses. The serial backend enforces a deterministic guardrail.

**Fixes:**

1. Set the serial CI-V speed to at least `115200` (recommended):
   Menu → Set → Connectors → CI-V → CI-V USB Baud Rate → **115200**.
2. If you must run lower for diagnostics, use explicit override:
   - Python API: `SerialBackendConfig(..., model="IC-7610", allow_low_baud_scope=True)` when using `create_radio(config)`
   - Env var: `ICOM_SERIAL_SCOPE_ALLOW_LOW_BAUD=1`

The IC-7610 logs a one-time warning when the override allows scope at low
baud. The shared guardrail logs a one-time warning on refusal and proceeds
without that warning when the override is enabled.

### Radio silent on USB (ports present, CI-V never answers)

**Symptom:** the serial ports are still listed, but the radio answers
nothing on CI-V — the identity read is never accepted and the station
stays in the radio-not-answering state (status `radio_not_responding`,
`lastError` names the port). The radio's USB audio interface may be gone
too. The running station reconnects by itself once the radio answers
again; no restart is needed.

**Likely cause:** RF on the USB cable. If the ports are present, the
identity is never accepted and (on the IC-705) the USB audio interface
is missing, suspect the cable — not the port or the settings: put a
ferrite on the cable and route it away from the antenna feedline, or
restart the radio. Replugging the cable or rebooting the radio recovers.

### Connection drops after ~30 seconds

**Symptom:** Commands work initially, then start timing out.

**Cause:** Keep-alive pings stopped. This shouldn't happen under normal use, but can occur if:

- The event loop is blocked for extended periods
- The Python process is suspended

The library sends pings every 500ms automatically. If the radio doesn't receive pings for its timeout period (usually 10–30 seconds), it drops the connection.

### Startup rejects retired application-auth flags

**Symptom:** `Application authentication was removed; remove --auth-token and --auth-token-file.`

Remove both retired flags from the service or supervisor launch arguments.
They fail during argument parsing, before radio startup, and no token file is
read (`src/rigplane/cli/__init__.py: _reject_retired_auth_option`).
`RIGPLANE_AUTH_TOKEN`, which 2.11 read, is no longer read anywhere in `src/`.
Python callers must omit `WebConfig.auth_token` or leave it empty
(`src/rigplane/web/server.py: WebConfig.__post_init__`).

Reachable Core HTTP and WebSocket clients need no application credential. If
`/api/v1/info` still returns `401`, check which process or intermediary answers
the URL; Core no longer performs the application-token check
(`src/rigplane/web/web_routing.py: dispatch_http_request`). Existing radio login
failures still require the radio credentials described above.

### Second resident start for the same radio is refused

**Symptom:** `Error: another rigplane process (pid 1234) is already serving this radio on this computer; stop it first`, exit 1.

Only one resident command (`web`, `station`, `serve`) may serve an explicitly named radio (`--host`/`--serial-port`) from one computer: once the backend config is built, each takes an exclusive OS file lock on a per-radio lock file before the radio is opened (`src/rigplane/cli/_instance_guard.py: acquire_resident_lock`), so a second start refuses instead of fighting over the radio's single session. Without `--host`/`--serial-port`, discovery broadcasts or serial probes run before the guard is taken. The rigctld backend is never guarded — an external rigctld accepts several clients. Stop the named process and start again. The OS releases the lock when the holder exits, including a kill, so a restart after a crash is never blocked. If the lock directory cannot be created, the start proceeds without the guard after one warning.

### One-shot command refused while a resident server holds the same radio

**Symptom:** `Error: another rigplane process (pid 1234) is already using this radio on this computer`, exit 1.

A one-shot command (`status`, `freq`, …) against a LAN or local-serial radio takes the same per-radio lock in `_run` (`src/rigplane/cli/__init__.py: _run`) and holds it for the run, so the one-shot refuses before the radio is opened instead of operating beside the running server. For LAN radios a second login from this computer makes the radio drop the running server's live session; for serial radios the port cannot be shared safely between two processes. Without `--host`/`--serial-port`, discovery runs before the lock (LAN discovery is a broadcast, not a login; serial discovery probes ports). Send the command to the running server instead (its HTTP API or rigctld; for a readiness check, `GET /readyz`), or stop the server first. In the reverse order — a resident start while a one-shot holds the lock — the start refuses once with the "already serving this radio" message above.

### `POST /api/v1/radio/connect` returns `backend_recovering`

**Symptom:** HTTP 409 response:

```json
{"error":"backend_recovering","message":"backend is already managing radio recovery"}
```

**Cause:** Backend is already in reconnect/recovery state. Parallel manual reconnect
requests are rejected intentionally.

**Fix:** Wait for `radio_ready=true` in state updates before retrying manual connect.
Do not spam reconnect requests from frontend automation loops.

### Mobile headset/lock-screen controls do nothing

**Symptom:** Volume/media buttons do not tune frequency and play/pause does not toggle PTT.

**Cause:** Browser does not expose the MediaSession API (`navigator.mediaSession`), so handlers are not registered.

**Fixes:**

1. Verify behavior in a browser/platform with MediaSession support.
2. Use on-screen controls as fallback (expected behavior on unsupported browsers).

## Command Issues

### SWR/ALC always returns 0

On an Icom radio the SWR and ALC meters report a value only during
transmit, so while receiving the **raw** meter read — `get_swr_meter()`
and `get_alc_meter()`, the unscaled 0–255 value — is commonly 0; the exact
receive-time value is up to the radio model, so do not treat it as a fault.
The calibrated `get_swr()` is a different quantity: it returns a ratio of
at least `1.0`, and it maps a raw 0 to the calibration floor of the active
profile (`1.0` on the IC-7610, and `1.0` as well when the profile has no SWR
calibration table). A steady `1.0` while receiving is that calibrated
reading, not a raw zero.

### CW text not sending

- Ensure the radio is in CW mode (`await radio.set_mode("CW")`)
- Check that CW keying speed is set appropriately on the radio
- Text must be ASCII; non-ASCII text raises `UnicodeEncodeError`

## Network Tips

### Static IP

Assign a static IP to your radio to avoid DHCP lease changes:

- IC-7610: **Menu → Set → Network → IP Address** — set to Manual
- Use an IP outside your DHCP range

### WiFi vs Ethernet

- **Ethernet** is more reliable with lower latency
- **WiFi** (IC-705) works but may experience higher packet loss
- For WiFi radios, increase the timeout: `timeout=10.0`

### VPN / Remote Access

The library works over VPN tunnels if UDP traffic is forwarded:

- Ensure your VPN supports UDP
- Allow ports 50001–50003
- Increase timeout for high-latency links
- Discovery (broadcast) won't work over VPN — specify the radio's IP directly

## Retry / Fail-Fast Policy

Recommended policy for real-radio automation:

- **Retry allowed (soft-fail):** idempotent reads (`get_*`) and non-critical telemetry.
- **Retry with recovery:** command timeout after all retries -> one reconnect recovery path -> retry command once.
- **Fail-fast (no blind retries):** safety-critical toggles (`PTT`, `power_control`, CW stop/start transactions) when state uncertainty is dangerous.
- **Always log on timeout:** command name, attempt, timeout flag, recovered flag, duration.

In integration soak, use structured JSON logs with canonical fields:

- `test`, `step`, `cmd`, `attempt`, `timeout`, `recovered`, `duration_ms`

## Soak / Integration Diagnostics

Use soak mode to capture rare timeout behavior with structured logs:

```bash
export ICOM_SOAK_SECONDS=120
pytest -m integration tests/integration/test_radio_integration.py::TestSoak::test_soak_retries_and_logging -q -s
```

Look for:

- `{"ev":"timeout", ...}` — timeout event
- `{"ev":"recover", ...}` — reconnect recovery attempts
- `SOAK_SUMMARY {...}` — final counters (`timeouts`, `timeouts_unrecovered`, etc.)

## Getting Help

1. Enable debug logging (see above)
2. [Open an issue](https://github.com/rigplane/rigplane-core/issues) with:
    - Your radio model
    - Python version
    - OS
    - Debug log output
    - Steps to reproduce

## CI-V Commands Timeout During Scope/Waterfall

**Symptom:** `get_freq()`, `get_rf_power()` etc. return cached values or raise
`TimeoutError` while scope/waterfall is active.

**Cause:** Fixed in v0.8.0. In earlier versions, the RX pump processed one packet
at a time. Scope data (~225 packets/sec) would queue ahead of command responses.

**Solution:** Upgrade to v0.8.0+. The drain-all RX pattern processes all queued
packets each iteration.

## UDP Errors in Logs (`peer=<host:port>`)

**Symptom:** log lines like:

- `UDP error [peer=192.168.1.50:50002] (#1): ...`
- `UDP error [peer=192.168.1.50:50001] (#100, suppressed 96): ...`

**What changed:** transport logs now include the remote endpoint in each UDP error
line. This helps distinguish which logical channel is failing.

**Port mapping (defaults):**

- `:50001` -> control/keepalive channel
- `:50002` -> CI-V command/state channel
- `:50003` -> audio channel

These are Icom's factory defaults and match the vast majority of deployments.
If the radio's menu has been changed, or the client was started with a custom
`--control-port` / `ICOM_PORT` (see `src/rigplane/cli/__init__.py`), the actual ports may
differ — CI-V and audio ports can also be reassigned by the radio's status
report (see `src/rigplane/_control_phase.py`). In that case, substitute your
session's ports in the filters below.

**How to interpret quickly:**

1. Mostly `:50003` errors -> audio path issue (network jitter/loss, remote link).
2. Repeated `:50002` errors -> command/state instability; expect CI-V retries/timeouts.
3. `:50001` errors -> session-level risk (keepalive/control path), reconnect likely.

**Important logging behavior:**

- First 3 UDP errors are logged individually.
- After that, logs are throttled and emitted every 100th event
  (`suppressed 96` at the 100th) to avoid log storms.

**Runbook:**

```bash
# Keep only UDP diagnostics from the daemon log (macOS default path; see
# "Daemon Logging and Rotation" in the CLI Reference for Linux and overrides)
rg "UDP error|UDP connection lost" ~/Library/Caches/rigplane/logs/rigplane.log

# Focus on CI-V channel failures only (replace 50002 if your session uses a custom CI-V port)
rg "peer=.*:50002" ~/Library/Caches/rigplane/logs/rigplane.log
```

If only one peer/port is noisy, troubleshoot that path first (audio, CI-V, or
control) instead of treating it as a generic network failure.

## Reconnect After Disconnect Takes Too Long

**Symptom:** After clicking Disconnect then Connect, the radio doesn't respond
for 30-60 seconds.

**Cause:** Fixed in v0.8.0. Earlier versions did a full disconnect (including
the control transport) and then a full reconnect with discovery. IC-7610 doesn't
respond to discovery for ~60s after a recent session.

**Solution:** v0.8.0 uses soft disconnect/reconnect — only the CI-V data stream
is closed. The control transport stays alive, so reconnect skips discovery and
authentication entirely. Reconnect takes ~1 second.

## Connection Fails With `civ_port=0`

**Symptom:** Log shows `Status: civ_port=0, audio_port=0` repeatedly.

**Cause:** The radio needs time to recover between connections. Rapid reconnects
(especially during development/testing) cause this.

**Solutions:**
1. Wait 30–60 seconds before reconnecting
2. v0.8.0+ uses optimistic default ports — connects instantly even with `civ_port=0`
3. If persistent: power-cycle the radio's network (Menu → Set → Network → LAN → Off/On)

## Retrying LAN Audio After Bounded Repair Fails

For session-managed LAN RX, the backend emits `AudioRecoveryState.FAILED`
after the third unsuccessful audio repair attempt. A caller can request a
new episode without releasing its RX subscription:

```python
from rigplane.radio_protocol import AudioRetryCapable

if isinstance(radio, AudioRetryCapable):
    accepted = await radio.retry_audio()
```

`accepted` means the command started or joined a repair task. It does not
confirm that frames arrived. A `False` result means no repair was started:
the backend must use LAN audio, retain session RX demand, have a connected
control session, and have no TX demand or active audio TX leg.
Concurrent retry commands join the active repair; a command
after its completion renews the episode's three-attempt budget. Repeated
failures still stop at that cap. Consumers should observe RX packets and
`on_audio_recovery` for the outcome; an individual task can finish after
re-arming, with subsequent silence continuing the same bounded episode.

The command rebuilds the audio transport and calls
`AudioSession.reestablish` to restore live demand. It adds no background
post-failure probe. Cancelling the command's waiter leaves the repair under
radio ownership; disconnect cancels the radio-owned task.
Python callers can pass `wait=False` to return acceptance immediately;
WebSocket and HTTP retry commands use this mode so repair does not hold up
the control receive loop. Acceptance does not confirm delivered audio.

Implementation: `core/radio_protocol.py: AudioRetryCapable`,
`runtime/radio.py: CoreRadio.retry_audio`,
`audio/rx_repair.py: RxSilenceRepair._run_audio_silence_repair`, and
`audio/session.py: AudioSession.reestablish`. Regression coverage:
`tests/test_audio_rebuild_demand.py: test_audio_cut_returns_with_one_retry_after_failed`.

## Audio Cuts Out on Mobile (Safari iOS)

**Symptom:** Audio stops when Safari goes to background, doesn't resume on return.

**Cause:** iOS suspends WebSocket connections and AudioContext in background tabs.

**Solution:** v0.8.0+ adds `visibilitychange` listener that resumes AudioContext
and reconnects the audio WebSocket when the tab returns to foreground. Audio
may stutter briefly during reconnection.

## Audio Stutters Over VPN/Tailscale

**Symptom:** Audio playback has gaps or stutters when accessing the Web UI remotely.

**Cause:** Network jitter from VPN tunneling.

**Solution:** The browser's RX player starts each schedule, and restarts after an
underrun, a floor ahead of real time, and drops frames that would queue beyond
a ceiling (defaults 50 ms and 300 ms; `frontend/src/lib/audio/rx-player.ts`).
Raise them on the server with `ICOM_AUDIO_RX_JITTER_FLOOR_MS` and
`ICOM_AUDIO_RX_JITTER_CEILING_MS`. For very high latency connections, this may
still be insufficient — consider a local deployment.

## LAN Audio Breaks Over WireGuard or Other UDP Tunnels

**Symptom:** Control and CI-V commands work, but LAN audio is choppy, chipmunky,
or loses whole chunks over a VPN/tunnel. This is most visible with high-rate
PCM modes such as IC-7610 `PCM_2CH_16BIT` at 48 kHz.

**Cause:** The radio may send one 20 ms audio frame as multiple UDP payloads.
For IC-7610 48 kHz stereo PCM, one frame is 3840 audio bytes and is normally
split across three payloads. If a tunnel path silently drops IP fragments, the
receiver may see only the small trailing packets and cannot reassemble the
original audio. This is a tunnel/path-MTU problem, not a radio capability
failure.

**Quick workaround:**

```bash
export ICOM_AUDIO_SAMPLE_RATE=16000
uv run rigplane --model IC-7610 --host 192.168.1.50 --user USER --pass-file .rigplane-pass web
```

16 kHz stereo PCM fits a 20 ms frame in one UDP packet and is usually adequate
for remote voice monitoring. Keep 48 kHz for full-fidelity LAN or well-tuned
VPN paths.

**MTU runbook:**

1. Capture on both tunnel endpoints while audio is running:
   `tcpdump -ni wg0 'udp and host <radio-or-peer-ip>'`.
2. Look for IP fragments, especially first fragments with `MF` set.
3. If first fragments disappear but small trailing fragments arrive, lower the
   tunnel interface MTU on both ends.
4. For WireGuard, remember to budget for outer IP/UDP/WireGuard overhead. The
   correct value depends on the WAN path; cellular/CGNAT/cloud paths often need
   smaller MTUs than a normal Ethernet LAN.
5. Re-run `rigplane --model IC-7610 audio probe --candidate-cooldown 35 --retry-rejected 1`
   after changing MTU and confirm packet counts are stable.

## Network Voice TX Is Noise, a Squeal, or Silent (IC-7610 MOD Input)

**Symptom:** Voice transmitted from the Web UI (or any network/LAN audio
client) comes out as broadband noise across the whole passband, as a rising
squeal (acoustic feedback — "the amplifier howls"), or as nothing audible at
all — while RX audio works perfectly.

**Cause:** The radio's **MOD Input** source for the **active mode group** is
set to `MIC` (or a combined option that includes MIC) instead of `LAN`.

MOD Input decides which audio source modulates the transmitter. The
microphone's PTT button only gates *keying* — it does not control whether the
mic is a modulation source. With MIC in the source list, the open microphone
modulates whenever TX is keyed by **any** source, including network/CI-V PTT
from rigplane. The result is open-mic room noise or speaker-to-mic feedback
(the rising squeal), while the clean LAN audio stream is ignored or mixed
underneath it.

**Fix:** Set the MOD Input source to `LAN` for the mode group you transmit
in. On the IC-7610: **Menu → Set → Connectors → MOD Input**, then pick the
entry for your mode group:

| Setting | Active when | Value for network voice TX |
|---------|-------------|----------------------------|
| **DATA OFF MOD** | SSB / CW / AM / FM with DATA off (normal voice) | `LAN` |
| **DATA1 MOD** | DATA1 sub-mode | `LAN` (only if you send network audio in DATA1) |
| **DATA2 MOD** | DATA2 sub-mode | `LAN` (rigplane manages this for WSJT-X packet modes) |
| **DATA3 MOD** | DATA3 sub-mode | `LAN` (only if used) |

For plain voice operation the setting that matters is **DATA OFF MOD** — that
is the group active in regular SSB/AM/FM.

!!! danger "Any option that includes MIC keeps the mic open"
    `LAN` is the option **without** MIC. Combined options (`MIC` plus
    anything) leave the microphone live during network-keyed TX, so room
    noise and feedback are transmitted even though you never pressed the
    mic's PTT button.

!!! note "This is a radio menu setting, not a rigplane problem"
    rigplane delivers a byte-perfect PCM stream to the radio (verified
    end-to-end). If network voice TX sounds wrong, check MOD Input first.

Switching back to the hand mic later: set **DATA OFF MOD** back to `MIC`.

## TX Audio Has No Modulation on macOS (Web UI / Bridge)

**Symptom:** PTT toggles ON, but transmitted audio is silent or very weak.

**Typical logs:**

- `audio: TX transcoder unavailable (opus codec missing?)`
- Opus library import failures from `opuslib`.

**Cause:** On macOS, `opuslib` may fail to locate Homebrew `libopus` automatically.

**Fixes:**

```bash
# Install libopus via Homebrew
brew install opus
```

Then restart the app and retest TX audio. See [macOS Opus Library Fix](../opuslib-macos-fix.md).

## Serial Backend Issues (IC-7610 USB)

### "No such file or directory: /dev/cu.usbserial-..."

**Symptom:** `FileNotFoundError` or `SerialException` when connecting.

**Causes:**
1. USB cable not connected
2. Radio not powered on
3. Wrong device path

**Solutions:**
```bash
# List available serial devices (macOS)
ls -l /dev/cu.usbserial-*

# Linux
ls -l /dev/ttyUSB*

# Wait 5-10 seconds after power-on for device to appear
```

### CI-V USB Port is linked to [REMOTE]

**Symptom:** Serial connection opens, but CI-V commands fail with timeout or NAK.

**Cause:** Radio's `CI-V USB Port` setting is `Link to [REMOTE]` instead of `Unlink from [REMOTE]`.

**Solution:**
1. On IC-7610: Menu → Set → Connectors → CI-V → **CI-V USB Port**
2. Set to **`Unlink from [REMOTE]`** (NOT `Link to [REMOTE]`)
3. Disconnect/reconnect USB cable
4. Retry connection

!!! danger "Critical Hardware Finding"
    With the IC-7610's USB port linked to `[REMOTE]`, serial CI-V commands are blocked (issue #146).

### USB audio device not found

**Symptom:** `AudioError` or `sounddevice` exception when starting audio.

**Causes:**
1. Wrong device name (an Icom radio's USB audio device is named `USB Audio CODEC`)
2. sounddevice/numpy not installed

**Solutions:**
```bash
# List available audio devices
rigplane --list-audio-devices
rigplane --list-audio-devices --json

# Audio dependencies ship with the core install (since v0.19); the legacy
# `[bridge]` extra still resolves but is now a no-op alias.
pip install rigplane
```

### Serial CI-V commands time out under load

**Symptom:** `TimeoutError` on CI-V commands when audio or scope is active.

**Causes:**
1. Baud rate too low for combined traffic
2. CI-V pacing too aggressive

**Solutions:**
```bash
# Increase serial CI-V pacing interval (default 25 ms on Icom)
export ICOM_SERIAL_CIV_MIN_INTERVAL_MS=80
rigplane --backend serial --model IC-7610 status

# Or use higher baud rate (radio setting)
# Menu → Set → Connectors → CI-V → CI-V USB Baud Rate → 115200
```

### USB audio RX works, but TX does not

**Symptom:** Can hear radio RX audio, but transmit from computer does not work.

**Causes:**
1. PTT not activated
2. Wrong TX device selected

**Solutions:**
```bash
# Verify TX device name matches RX
rigplane --list-audio-devices
```

`audio tx` plays the file through the radio's resolved serial audio path.
To pin the radio's USB playback device, put the global `--tx-device` before
`audio tx`. Use a mono 16-bit PCM WAV at the selected sample rate (48 kHz
by default):

```bash
rigplane --backend serial --model IC-7610 --tx-device "USB Audio CODEC" audio tx --in tx.wav --channels 1
```

For `audio bridge`, the subcommand's `--tx-device` selects the virtual
audio capture endpoint that feeds the bridge.

### Permission denied on /dev/cu.usbserial-*

**Symptom:** `PermissionError` when opening serial device.

**Cause:** User lacks permissions (rare on macOS, more common on Linux).

**Solutions:**
```bash
# Linux: add user to dialout group
sudo usermod -a -G dialout $USER
# Logout/login required

# macOS: check ownership (typically world-readable by default)
ls -l /dev/cu.usbserial-*
# Should show: crw-rw-rw- root wheel

# Temporary workaround (not recommended for production)
sudo chmod 666 /dev/cu.usbserial-XXXXXX
```

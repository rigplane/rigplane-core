---
description: Configure RigPlane backends, credentials, and runtime options — LAN versus USB serial, environment variables, and per-radio configuration tips.
---

# Configuration

## Backend Selection

rigplane supports four backends selected via `--backend`:

| Backend | Description |
|---------|-------------|
| `lan` | Connects over UDP to the radio's LAN interface |
| `serial` | Connects via USB CI-V serial port + USB audio devices |
| `yaesu-cat` | Yaesu text CAT over a USB serial port |
| `rigctld` | An external Hamlib `rigctld` process over TCP |

Without `--backend`, the CLI picks the backend from the model's profile; see
the `--backend` option in the [CLI reference](cli.md).

## LAN Backend Parameters

| Parameter | Python API | CLI Flag | Env Var | Default | Description |
|-----------|-----------|----------|---------|---------|-------------|
| Host | `host` | `--host` | `ICOM_HOST` | — (the CLI auto-discovers when unset) | Radio IP address |
| Port | `port` | `--control-port` | `ICOM_PORT` | `50001` | Control port |
| Username | `username` | `--user` | `ICOM_USER` | `""` | Auth username |
| Password | `password` | `--pass-file` (`--pass` is deprecated) | `ICOM_PASS` | `""` | Auth password |
| CI-V Address | `radio_addr` | `--radio-addr` | — | from the radio profile (`model`) | Radio's CI-V address |
| Timeout | `timeout` | `--timeout` | — | `5.0` | Operation timeout (seconds) |

## Serial Backend Parameters

| Parameter | Python API | CLI Flag | Env Var | Default | Description |
|-----------|-----------|----------|---------|---------|-------------|
| Device | `device` | `--serial-port` | `ICOM_SERIAL_DEVICE` | — | Serial device path (required) |
| Baud rate | `baudrate` | `--serial-baud` | `ICOM_SERIAL_BAUDRATE` | `115200` | CI-V baud rate |
| PTT mode | `ptt_mode` | `--serial-ptt-mode` | `ICOM_SERIAL_PTT_MODE` | `civ` | Serial PTT control mode (`civ` supported) |
| RX device | `rx_device` | `--rx-device` | `ICOM_USB_RX_DEVICE` | auto | USB audio RX device selector (name, index, or hardware id) |
| TX device | `tx_device` | `--tx-device` | `ICOM_USB_TX_DEVICE` | auto | USB audio TX device selector (name, index, or hardware id) |
| Capture mode | `capture_mode` | `--usb-capture-mode` | `ICOM_USB_CAPTURE_MODE` | `shared` | Windows capture mode of the USB audio codec: `shared` or `exclusive-preferred` ([details](#windows-capture-mode)) |
| CI-V Address | `radio_addr` | `--radio-addr` | — | from the radio profile (`model`) | Radio's CI-V address |
| Timeout | `timeout` | `--timeout` | — | `5.0` | Operation timeout (seconds) |

```bash
# Serial backend quick start
export ICOM_SERIAL_DEVICE=/dev/cu.usbserial-XXXX
rigplane --backend serial --model IC-7610 status
rigplane --backend serial --model IC-7610 freq 14.074m

# List available USB audio devices
rigplane --list-audio-devices
```

### Windows capture mode

On Windows, the default AI noise suppression ("Audio enhancements") of a
capture input can gate a radio's receive audio into digital silence. The
`capture_mode` of a serial or Yaesu CAT radio decides how its USB audio codec
is opened:

- `shared` (default): the codec is opened through the Windows shared audio
  engine (MME). Other programs, WSJT-X pointed at the codec for example, can
  use the codec at the same time. If the receive audio stays silent, turn off
  "Audio enhancements" for that input in Windows Sound settings. RigPlane
  changes no Windows setting; it shows a notice that names this fix when the
  input stays silent.
- `exclusive-preferred`: both directions are paired on WASAPI and opened in
  WASAPI exclusive mode, which bypasses the engine and its effects. While
  RigPlane holds the codec no other program can use it. When Windows refuses
  the exclusive open (the codec is busy), RigPlane opens it in shared WASAPI
  instead and logs that once.

Saved device selectors that name a host API (for example `MME|name:...`) keep
working in `exclusive-preferred`: they resolve to the same endpoint on WASAPI.
Other platforms ignore the setting.

## Connection Parameters (LAN, reference)

## CI-V Addresses

Each Icom radio model has a default CI-V address. You can also configure a custom address in the radio's menu.

| Radio | Default CI-V Address |
|-------|---------------------|
| IC-7610 | `0x98` |
| IC-7300 | `0x94` |
| IC-705 | `0xA4` |
| IC-9700 | `0xA2` |

```python
from rigplane import create_radio, LanBackendConfig

# IC-7610 (default radio_addr 0x98)
config = LanBackendConfig(host="192.168.1.100", username="u", password="p", model="IC-7610")
async with create_radio(config) as radio:
    ...

# IC-705
config = LanBackendConfig(host="192.168.1.101", username="u", password="p", model="IC-705", radio_addr=0xA4)
async with create_radio(config) as radio:
    ...

# Custom CI-V address
config = LanBackendConfig(host="192.168.1.100", username="u", password="p", model="IC-7610", radio_addr=0x42)
async with create_radio(config) as radio:
    ...
```

## Port Architecture

The Icom LAN protocol uses three UDP ports:

| Port | Default | Purpose |
|------|---------|---------|
| Control | 50001 | Authentication, session management, keep-alive |
| CI-V | 50002 | CI-V command exchange (frequency, mode, etc.) |
| Audio | 50003 | RX/TX audio streaming |

The CI-V and audio ports are **negotiated during the handshake** — the library discovers them automatically from the radio's status packet. You only need to specify the control port.

## Integration/Test Environment Flags

| Env Var | Purpose |
|---------|---------|
| `ICOM_ALLOW_POWER_CONTROL=1` | Enable guarded power off/on integration test |
| `ICOM_SOAK_SECONDS=<N>` | Run soak integration for N seconds |
| `ICOM_CIV_MIN_INTERVAL_MS=<ms>` | Tune CI-V pacing interval in commander |
| `ICOM_SERIAL_CIV_MIN_INTERVAL_MS=<ms>` | Serial-backend CI-V pacing override (default 25 ms Icom, 50 ms Xiegu) |
| `ICOM_SERIAL_SCOPE_ALLOW_LOW_BAUD=1` | Override serial scope low-baud guardrail (use with caution) |
| `ICOM_STRICT_FRONTEND=1` | Enable strict ATT/PREAMP integration profile (fail instead of skip) |

## Environment Variable Setup

### Bash / Zsh

Add to `~/.bashrc`, `~/.zshrc`, or `~/.profile`:

```bash
export ICOM_HOST=192.168.1.100
export ICOM_USER=myuser
export ICOM_PASS=mypass
```

### Fish

```fish
set -Ux ICOM_HOST 192.168.1.100
set -Ux ICOM_USER myuser
set -Ux ICOM_PASS mypass
```

### `.env` File (for scripts)

Core reads the process environment and ships no `.env` loader: source the
file into the environment before launching RigPlane.

```bash
# .env
ICOM_HOST=192.168.1.100
ICOM_USER=myuser
ICOM_PASS=mypass
```

```bash
set -a; source .env; set +a
rigplane --model IC-7610 status
```

!!! warning "Security"
    Never commit `.env` files or credentials to version control. See [Security](../SECURITY.md) for best practices.

## Timeout Tuning

The default 5-second timeout works well for local networks. Adjust if needed:

```python
from rigplane import create_radio, LanBackendConfig

# Fast local network
config = LanBackendConfig(host="192.168.1.100", username="u", password="p", model="IC-7610", timeout=2.0)
async with create_radio(config) as radio:
    ...

# Over VPN or high-latency link
config = LanBackendConfig(host="10.0.0.100", username="u", password="p", model="IC-7610", timeout=15.0)
async with create_radio(config) as radio:
    ...
```

The timeout applies to:

- Discovery handshake
- Login/authentication
- Each individual CI-V command
- Status packet reception

## Logging

The library uses Python's standard `logging` module. Enable debug output to troubleshoot connection issues:

```python
import logging

# See all rigplane internal messages
logging.basicConfig(level=logging.DEBUG)

# Or target specific modules
logging.getLogger("rigplane.core.transport").setLevel(logging.DEBUG)
logging.getLogger("rigplane.runtime.radio").setLevel(logging.DEBUG)
```

Log levels:

| Level | What you'll see |
|-------|----------------|
| `ERROR` | Connection failures, protocol errors |
| `WARNING` | Retransmits, missing packets, fallbacks |
| `INFO` | Connection lifecycle events (connect, auth, disconnect) |
| `DEBUG` | Every packet sent/received, sequence numbers, raw data |

---
robots: noindex, follow
---

# Radio Protocol — Multi-Backend Architecture

## Overview

The Radio Protocol defines a vendor-neutral interface for controlling amateur
radio transceivers. Any provider/backend that implements the `Radio` protocol
can be used with the Web UI, rigctld server, and CLI without modification.
Native providers and the released external rigctld provider meet the same
contract; consumer layers should not depend on which path is underneath.

```
┌──────────────────────────────────────────────┐
│          Web UI  /  rigctld  /  CLI           │
├──────────────────────────────────────────────┤
│          Radio Protocol (core)                │
│  ┌──────────────┬─────────────┬────────────┐ │
│  │ AudioCapable │ ScopeCapable│ DualRxCap. │ │
│  └──────────────┴─────────────┴────────────┘ │
├────────┬──────────┬──────────┬───────────────┤
│IcomLAN │IcomSerial│ YaesuCAT │rigctldExtern. │
└────────┴──────────┴──────────┴───────────────┘
```

## Core Protocol: `Radio`

Every provider/backend **must** implement this. It covers the essentials that any
transceiver supports.

```python
from rigplane.radio_protocol import Radio

class MyRadio:
    """Implements Radio protocol."""

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    
    @property
    def connected(self) -> bool: ...

    # Frequency (Hz)
    async def get_freq(self, receiver: int = 0) -> int: ...
    async def set_freq(self, freq: int, receiver: int = 0) -> None: ...

    # Mode → ("USB", filter_num_or_None)
    async def get_mode(self, receiver: int = 0) -> tuple[str, int | None]: ...
    async def set_mode(self, mode: str, filter_width: int | None = None, receiver: int = 0) -> None: ...

    # DATA mode (USB-D, LSB-D for digital modes)
    async def get_data_mode(self) -> bool: ...
    async def set_data_mode(self, on: int | bool, receiver: int = 0) -> None: ...

    # TX
    async def set_ptt(self, on: bool) -> None: ...

    # Meters
    async def get_s_meter(self, receiver: int = 0) -> int: ...
    async def get_swr(self) -> float: ...

    # Power (0-255 normalised)
    async def get_rf_power(self) -> int: ...
    async def set_rf_power(self, level: int) -> None: ...

    # Levels (0-255 normalised)
    async def set_af_level(self, level: int) -> None: ...
    async def set_rf_gain(self, level: int) -> None: ...
    async def set_squelch(self, level: int) -> None: ...

    # State
    @property
    def radio_state(self) -> RadioState: ...
    @property
    def model(self) -> str: ...
    @property
    def capabilities(self) -> set[str]: ...

    # Server integration
    def set_state_change_callback(self, callback) -> None: ...
    def set_reconnect_callback(self, callback) -> None: ...
```

### Standard Mode Names

Cross-vendor mode strings used in `get_mode()` / `set_mode()`:

| Mode | Description |
|------|-------------|
| `USB` | Upper Sideband |
| `LSB` | Lower Sideband |
| `CW` | CW (normal) |
| `CWR` | CW Reverse |
| `AM` | Amplitude Modulation |
| `FM` | Frequency Modulation |
| `RTTY` | RTTY (normal) |
| `RTTYR` | RTTY Reverse |
| `PSK` | PSK |
| `DV` | D-STAR Digital Voice |
| `DD` | D-STAR Data |

### Standard Capability Tags

Returned by `radio.capabilities`:

| Tag | Meaning |
|-----|---------|
| `audio` | Audio streaming (RX/TX) |
| `scope` | Spectrum scope / panadapter |
| `dual_rx` | Dual independent receivers |
| `meters` | S-meter, SWR, power readings |
| `tx` | Transmit capability |
| `cw` | CW keyer |
| `attenuator` | Attenuator control |
| `preamp` | Preamplifier control |
| `rf_gain` | RF gain control |
| `af_level` | AF output level control |
| `squelch` | Squelch control |
| `nb` | Noise blanker |
| `nr` | Noise reduction |

## Optional Protocols

### `AudioCapable`

For radios that support audio streaming — either over LAN (Icom) or via USB audio device (serial-connected radios).

```python
from rigplane.radio_protocol import AudioCapable

if isinstance(radio, AudioCapable):
    # Direct callback API
    await radio.start_audio_rx_opus(callback)
    await radio.push_audio_tx_opus(opus_data)
    await radio.stop_audio_rx_opus()

    # AudioBus pub/sub (recommended for multi-consumer)
    bus = radio.audio_bus
    async with bus.subscribe(name="my-consumer") as sub:
        async for packet in sub:
            process(packet.data)
```

#### AudioBus

The `audio_bus` property provides a pub/sub distribution system for sharing audio RX streams across multiple consumers. First subscriber triggers RX start, last unsubscribe stops it.

```python
# Multiple consumers sharing the same stream
web_sub = radio.audio_bus.subscribe(name="web-audio")
bridge_sub = radio.audio_bus.subscribe(name="audio-bridge")

await web_sub.start()
await bridge_sub.start()

# Both receive the same opus packets independently
async for packet in web_sub:
    send_to_browser(packet)
```

### `ScopeCapable`

For radios with spectrum/panadapter output.

```python
from rigplane.radio_protocol import ScopeCapable

if isinstance(radio, ScopeCapable):
    await radio.enable_scope(span=100_000)
    await radio.disable_scope()
```

### `DualReceiverCapable`

For radios with two independent receivers (e.g. IC-7610 Main/Sub).

```python
from rigplane.radio_protocol import DualReceiverCapable

if isinstance(radio, DualReceiverCapable):
    await radio.vfo_exchange()   # swap Main ↔ Sub
    await radio.vfo_equalize()   # Sub = Main
```

## Implementing a New Provider/Backend

1. Decide whether the radio needs a native provider or belongs on the
   Hamlib-backed provider path.
2. Create a class that implements `Radio` (and optional protocols as needed),
   or map Hamlib control into the same capability model.
3. Register it in the radio factory.
4. The Web UI, rigctld, and CLI will work through the same contract.

```python
from rigplane.radio_protocol import Radio
from rigplane.radio_state import RadioState, ReceiverState

class YaesuRadio:
    """Yaesu CAT protocol backend."""

    def __init__(self, port: str, model: str = "FTX-1"):
        self._port = port
        self._model = model
        self._state = RadioState()
        self._connected = False

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[str]:
        return {"meters", "tx"}  # no audio/scope over CAT

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def radio_state(self) -> RadioState:
        return self._state

    async def connect(self) -> None:
        # Open serial port, configure baud rate...
        self._connected = True

    async def disconnect(self) -> None:
        # Close serial port...
        self._connected = False

    async def get_freq(self, receiver: int = 0) -> int:
        # Send "FA;" CAT command, parse response
        ...

    async def set_freq(self, freq: int, receiver: int = 0) -> None:
        # Send "FA{freq:011d};" CAT command
        ...

    # ... implement remaining Radio methods ...
```

## Backend Comparison

### IC-7610: LAN vs Serial

| Feature | LAN Backend | Serial Backend |
|---------|-------------|----------------|
| **Transport** | UDP (ports 50001/2/3) | USB CI-V serial + USB audio devices |
| **Protocol** | CI-V over UDP | CI-V over serial + USB audio |
| **Control (freq/mode/PTT)** | ✅ Full | ✅ Full |
| **Meters (S/SWR/ALC)** | ✅ Full | ✅ Full |
| **Audio RX** | ✅ PCM/µLaw over UDP (Opus only toward the browser) | ✅ USB audio device |
| **Audio TX** | ✅ PCM/µLaw over UDP (Opus only toward the browser) | ✅ USB audio device |
| **Scope/Waterfall** | ✅ Full (~225 pkt/s) | ⚠️ Requires ≥115200 baud* |
| **Dual Receiver (Command29)** | ✅ Full | ✅ Full |
| **Remote Access** | ✅ Over LAN/VPN | ❌ USB only (local) |
| **Discovery** | ✅ UDP broadcast | ✅ CI-V auto-probe |
| **Setup** | IP, username, password | USB cable + device path |
| **Tested Models** | IC-7610 | IC-7610 |

\* **Scope guardrail**: Serial backend enforces minimum 115200 baud for scope/waterfall due to high CI-V packet rate. Lower baud rates risk command timeout/starvation. Override via `allow_low_baud_scope=True` or `ICOM_SERIAL_SCOPE_ALLOW_LOW_BAUD=1` (use with caution).

### Cross-Vendor Comparison

| Feature | Icom LAN | Icom Serial | Yaesu CAT |
|---------|----------|-------------|-----------|
| **Transport** | UDP | USB Serial | USB Serial |
| **Protocol** | CI-V | CI-V | CAT |
| **Audio** | LAN (PCM/µLaw; Opus only toward the browser) | USB Audio Device | USB Audio Device |
| **Scope** | ✅ (IC-7610) | ⚠️ (IC-7610, ≥115200 baud) | ❌ |
| **Dual RX** | ✅ (IC-7610) | ✅ (IC-7610) | Per model: ✅ FTX-1 (two receivers, `dual_rx` declared) · ❌ FT-991A (one receiver) |
| **Radios** | IC-7610 | IC-7610 | FTX-1, FT-991A |

In a stock install, the bundled native profiles cover the models listed above (unless the caller supplies an explicit `RadioProfile`; external `rigctld` does not require a shipped native profile). The IC-7851 has a CI-V address entry (`0x8E`) but no bundled profile in 3.5.1; see [Radio Models](api/radios.md).

## Migration and Backward Compatibility

### Existing Code (LAN Backend)

Pass the radio's model to `IcomRadio`:

```python
from rigplane import IcomRadio

async with IcomRadio("192.168.1.100", username="user", password="pass", model="IC-7610") as radio:
    freq = await radio.get_frequency()
```

### New Code (Backend Factory)

For new code or when adding serial backend support, use the **typed config factory**:

```python
from rigplane.backends.factory import create_radio
from rigplane.backends.config import LanBackendConfig, SerialBackendConfig

# LAN backend via factory (explicit)
lan_config = LanBackendConfig(
    host="192.168.1.100",
    username="user",
    password="pass",
    model="IC-7610",
)
radio = create_radio(lan_config)

# Serial backend via factory
serial_config = SerialBackendConfig(
    model="IC-7610",
    device="/dev/cu.usbserial-XXXXXX",
    baudrate=115200,
)
radio = create_radio(serial_config)

# Both return a Radio protocol-compliant instance
async with radio:
    freq = await radio.get_frequency()
```

### CLI Backward Compatibility

Name the radio's model with `--model`:

```bash
# Default: LAN backend
rigplane --model IC-7610 status
rigplane --model IC-7610 freq 14.074m

# Explicit LAN backend
rigplane --model IC-7610 --backend lan status

# New: Serial backend
rigplane --backend serial --model IC-7610 --serial-port /dev/cu.usbserial-XXXXXX status
```

### Web UI and rigctld

Web UI and rigctld now support backend selection via CLI flags. Without
`--backend`, the backend follows the model's profile; for the IC-7610 in these
examples that is LAN.

```bash
# Web UI: LAN backend (default)
rigplane --model IC-7610 web

# Web UI: Serial backend
rigplane --backend serial --model IC-7610 --serial-port /dev/cu.usbserial-XXXXXX web

# rigctld: LAN backend (default)
rigplane --model IC-7610 serve

# rigctld: Serial backend
rigplane --backend serial --model IC-7610 --serial-port /dev/cu.usbserial-XXXXXX serve
```

### Consumer Code (Web/rigctld/CLI)

Consumer runtime paths (`web/`, `rigctld/`, and CLI command execution) are
factory-backed and program against the `Radio` protocol, so no consumer changes
are needed when adding new backends.

**Boundary rule**: `web/` and `rigctld/` must not import concrete radio classes;
they depend only on `radio_protocol.Radio` and capability protocols. The CLI
still keeps narrow `IcomRadio` helper imports, but backend selection at runtime
goes through `create_radio(...)`.

### Capability Detection

Use runtime capability detection for optional features:

```python
from rigplane.radio_protocol import AudioCapable, ScopeCapable

radio = create_radio(config)  # LAN or serial

async with radio:
    # Audio
    if isinstance(radio, AudioCapable):
        await radio.start_audio_rx_opus(on_audio)
    
    # Scope
    if isinstance(radio, ScopeCapable):
        await radio.enable_scope()
```

### Migration Checklist

- [x] **Existing LAN code**: Pass the radio's `model=` to `IcomRadio`
- [x] **New backend-agnostic code**: Use `create_radio(config)` factory
- [x] **CLI**: Name the model with `--model`; add `--backend serial` for serial
- [x] **Web/rigctld**: Name the model with `--model`; add `--backend serial` for serial
- [x] **Capability-specific code**: Use `isinstance(radio, AudioCapable)` checks
- [x] **Tests**: Use `Radio` protocol for mocks, not concrete `IcomRadio`

### IC-7610 USB Hardware Note

For the IC-7610 serial backend, set **Menu → Set → Connectors → CI-V → CI-V USB
Port** to `Unlink from [REMOTE]` (the radio's default), not `Link to [REMOTE]`.
`Link to [REMOTE]` blocked serial CI-V control on live hardware in issue `#146`.

### Default Backend Selection

| Context | Default Backend | Override |
|---------|-----------------|----------|
| CLI | Follows the model's profile; see `--backend` in the [CLI reference](guide/cli.md) | `--backend` |
| Python API (legacy) | LAN (`IcomRadio` adapter) | Use `create_radio(SerialBackendConfig(...))` |
| Python API (new) | Explicit via config | `LanBackendConfig`, `SerialBackendConfig`, `YaesuCatBackendConfig` or `RigctldBackendConfig` |
| Web UI (`web`) | Same as the CLI | `--backend` |
| rigctld (`serve`) | Same as the CLI | `--backend` |

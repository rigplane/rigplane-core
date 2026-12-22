---
description: Install RigPlane from PyPI on macOS, Linux, or Windows — Python 3.11+ requirements, optional extras, and verifying the install against a real radio.
---

# Installation

## Requirements

- **Python 3.11+**
- A supported radio: see [Supported Radios](radios.md)
- For a LAN radio, network access to it; auto-discovery needs the same subnet
- For USB audio capture or a local audio bridge on Debian, Ubuntu, or Raspberry
  Pi OS (including aarch64), install the native PortAudio library:

  ```bash
  sudo apt install libportaudio2
  ```

  If RX reports "Audio library missing", install the package and restart
  RigPlane. The Python `sounddevice` dependency alone does not supply this
  system library on Linux.

## Install from PyPI

```bash
pip install rigplane
```

This installs the current RigPlane 3.5 release. Upgrading from 2.x? 3.x requires the radio model,
so read [What's New in 3.0](../whats-new.md) and the
[migration guide](../migrate.md) first. To stay on 2.x for now, pin it with
`pip install "rigplane<3"`.

The prebuilt wheel includes the Web UI and does not require Node.js or npm.
If pip must build from a source distribution instead, follow the source-build
requirements below.

## Install from Source

Building from a Git checkout or source distribution requires Node.js and npm.
The build runs `npm ci` and downloads frontend dependencies from the npm
registry unless they are already cached. The source-distribution install path
has been verified with Node.js 20.20.2 and npm 10.8.2; this is the tested
toolchain, not a claim that other versions are supported.

```bash
git clone https://github.com/rigplane/rigplane-core.git
cd rigplane-core
pip install -e .
```

## Development Install

For running tests and contributing:

```bash
git clone https://github.com/rigplane/rigplane-core.git
cd rigplane-core
pip install -e ".[dev]"
```

## Optional Dependencies

```bash
pip install rigplane[scope]    # Scope PNG rendering (pillow)
pip install rigplane[tls]      # HTTPS with auto-generated certs (cryptography)
pip install rigplane[webrtc]   # WebRTC audio transport (aiortc)
```

!!! note "Audio bridge included by default (since v0.19)"
    `opuslib`, `sounddevice`, and `numpy` are now part of the core install.
    `pip install rigplane` is enough for the Web UI, audio bridge, and Opus
    codec support — no extras needed.

    The legacy `[audio]` and `[bridge]` extras are preserved as no-op
    aliases so existing install commands keep working.

    On Windows x64, sounddevice is held below 0.5 because the PortAudio build
    bundled with 0.5.x crashed the process during initialisation on our
    Windows runner. The hold excludes Windows ARM64, which has no 0.4.x
    build.

## Verify Installation

```bash
# Check the CLI is available
rigplane --help

# Or run as a module
python -m rigplane --help
```

## Radio Setup

Before connecting, ensure your radio is configured for LAN control:

### IC-7610

1. **Menu → Set → Network** — configure IP address (static recommended)
2. **Menu → Set → Network → Network Control** — set to ON
3. **Menu → Set → Network → Network User1** — set an ID and a password
4. Default port: **50001**

### IC-705

1. **Menu → Set → WLAN Set** — connect to your WiFi network
2. **Menu → Set → WLAN Set → Remote Settings → Network Control** — set to ON (takes effect
   after the radio restarts)
3. **Menu → Set → WLAN Set → Remote Settings → Network User1** — set an ID and a password of
   8 to 16 characters
4. Default port: **50001**

### IC-7300

The IC-7300 does **not** have LAN/WiFi connectivity. Use the **USB serial backend** instead:

```bash
rigplane --backend serial --model IC-7300 --serial-port /dev/cu.usbserial-XXXXX status
```

See the [IC-7300 USB Setup guide](ic7300-usb-setup.md) for details.

!!! tip "Static IP Recommended"
    Assign a static IP to your radio to avoid connection issues after DHCP lease changes.

!!! warning "Firewall"
    Ensure UDP ports **50001-50003** are open between your computer and the radio.

---
description: Drive the RigPlane spectrum display from an SDR (RTL-SDR first) — remote SoapySDR quick start, HF direct sampling, ppm correction, antenna-tap versus IF-tap support, span limits, environment variables, and the licensing boundary.
---

# SDR Panadapter Scope

RigPlane can drive the spectrum display (`/api/v1/scope`) from a
software-defined radio instead of the radio's built-in scope: a panadapter
that follows the VFO as you tune and freezes while you transmit.
The documented setup uses SoapySDR's `driver=remote` to talk to a SoapySDR
server. An RTL-SDR works today. Process-level plugin isolation depends on
the effective SoapySDR search path described below.

## Quick start

On the machine with the RTL-SDR, install SoapySDR with the RTL-SDR module
(package names vary by distribution; `soapysdr-module-rtlsdr` on Debian/Ubuntu)
and start the SoapySDR server so it can see the stick. RigPlane always talks to
that server over the `remote` driver — on a Station with the SDR attached, or
on a desktop with the SDR plugged in locally, the server is on loopback:

```bash
rigplane --model IC-7610 --host radio.example web \
  --sdr-device driver=remote,remote=127.0.0.1
```

(Radio connection flags — `--model`, `--host` — go before `web`.
`--listen` after `web` sets only the web server's own bind address.)

Both `web` and `station` accept `--iq-source` with a JSON object containing
`kind` and `params`. For example, use
`--iq-source '{"kind":"soapy","params":{"device_args":"driver=rtlsdr"}}'`.
Radio LAN IQ uses the wire settings from the radio profile and takes the LAN
host in `params`.

The default `--scope-source auto` prefers a configured SDR, then the radio
scope, then audio FFT. Choose a device under **IQ devices** in the panorama
toolbar. RigPlane chooses its path and shows the reason and sample rate.
If the SDR fails, the toolbar shows the error. To switch sources, restart
with `--scope-source hardware` or `--scope-source audio_fft` as available.

## RTL-SDR notes

### HF reception (direct sampling)

An RTL-SDR V3 reaches HF through its direct-sampling input; enable it with
`--sdr-setting direct_samp=2`. The V4 stick switches to HF automatically and
needs no setting. Repeat `--sdr-setting` for multiple `KEY=VAL` pairs.

### Frequency correction (ppm)

Every RTL-SDR stick has a small frequency error, in parts per million. Once you
know yours (comparing a known signal against where it appears), correct it with
`--sdr-ppm 23`.

### Antenna tap and IF tap

Supported: an antenna tap, where the SDR sees the same RF the radio hears (an
RF splitter or a second antenna on the same band). Leave `--sdr-offset-hz` at
its default of 0 and do not pass `--sdr-invert`. The SDR follows the radio VFO
and the display is labelled in RF.

Not supported yet: an IF tap, where the SDR is connected to the radio's
intermediate-frequency output (for example the 69.450 MHz tap on an FT-991A or
a 9 MHz tap). `--sdr-offset-hz` and `--sdr-invert` do not implement it. The
offset only shifts the frequency the SDR is tuned to (VFO + offset), so the SDR
leaves the IF and is retuned on every VFO change, and the spectrum frames are
labelled with the SDR's own centre frequency, not with the RF frequency. With
an IF tap the display therefore shows the wrong frequencies and does not follow
the radio. Do not use these two flags for an IF tap.

Proper IF-tap support, where the SDR stays on the IF and the display is mapped
back to RF, is planned and tracked as open work. This section will be updated
when it lands.

### Span limit

The display span must fit inside the sampled bandwidth with guard room:
`--sdr-span-hz` may not exceed 0.6 × `--sdr-sample-rate`
(`runtime.py: SPAN_LIMIT_RATIO`). The default span is a quarter of the sample
rate (`controller.py: DEFAULT_SPAN_DIVISOR`); at the default 2.4 Msps that is
600 kHz. Widen the span by raising the sample rate first.

## Radio LAN IQ

A radio's own LAN IQ can replace a separate SDR: Xiegu UDP carries 48,000 complex samples/s (±24 kHz); the G7250 profile sets centre = VFO + 8 kHz and 40 kHz usable bandwidth from measured data. Startup writes the VFO, so it waits for a settled, known, in-range centre. The receive port has one exclusive owner. A temporary name-resolution failure leaves the source open and silent; resolution retries at the stall interval. Datagrams must fit IPv4 UDP (`samples_per_datagram <= 16376`). No stop/keepalive exists; the radio streams until powered off. Server and CLI wiring arrives in a follow-up. The G7250 network port has two modes, HDSDR (this IQ stream) and wfview (network control); the radio offers one at a time, so IQ panorama and network control are not available together. See [Xiegu G7250](radios.md#xiegu-g7250).

## Status in the Web UI state

The public state payload carries a live `sdr` object
(`state_schema.py: SdrStatusPublic`): `state` (`disabled`, `starting`,
`streaming`, `reconnecting`, or `error` with the message in `lastError`),
plus `sourceKind`, a safe `device` label, `sampleRateHz`, `spanHz`, `txFrozen`
and `overflowCount`. `reasonCode` and `message` describe a failure. The selected
device's `deviceId` and `deviceFrameSeq` arrive once acquisition has resolved
its selector and produced usable pixels. IQ frames carry the same opaque
`deviceId` (`scope_source.py: IqFftSource`); sequence numbers only order frames.
Providers that report
retunes by another program supply `externalCenterHz` and, when known,
`externalMode`.

## Environment variables

Every `--sdr-*` flag has an `RIGPLANE_SDR_*` environment variable fallback
(`env_config.py: get_sdr_env_overrides`). A flag given on the command line wins
over the environment; a set-but-invalid variable stops startup with an error
naming the variable.

| Variable | Maps to flag | Example |
|---|---|---|
| `RIGPLANE_SCOPE_SOURCE` | `--scope-source` | `sdr` |
| `RIGPLANE_SDR_DEVICE` | `--sdr-device` | `driver=remote,remote=127.0.0.1` |
| `RIGPLANE_SDR_SAMPLE_RATE` | `--sdr-sample-rate` | `2400000` |
| `RIGPLANE_SDR_GAIN` | `--sdr-gain` | `32.5` or `auto` |
| `RIGPLANE_SDR_PPM` | `--sdr-ppm` | `23` |
| `RIGPLANE_SDR_OFFSET_HZ` | `--sdr-offset-hz` | `8830000` |
| `RIGPLANE_SDR_SPAN_HZ` | `--sdr-span-hz` | `600000` |
| `RIGPLANE_SDR_INVERT` | `--sdr-invert` | `1` |
| `RIGPLANE_SDR_SETTINGS` | `--sdr-setting` (repeatable) | `direct_samp=2,biastee=true` |

## Licensing boundary (GPL)

SoapySDR plugins can load GPL-licensed libraries such as `librtlsdr`. In the
remote setup, the SoapySDR server next to the hardware drives the device.
Before importing SoapySDR, RigPlane's `apply_remote_only_env()` attempts to
restrict local plugin discovery by replacing the default search root and
pointing `SOAPY_SDR_PLUGIN_PATH` at the remote module's directory. An existing
`SOAPY_SDR_PLUGIN_PATH` takes precedence. If RigPlane cannot find the remote
module, it logs a warning and continues without restricting the search path.
In either case, local plugins can load if the effective search path includes
them.

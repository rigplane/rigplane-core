---
description: Drive the RigPlane spectrum display from an SDR (RTL-SDR first) — remote SoapySDR quick start, HF direct sampling, ppm correction, antenna-tap versus IF-tap support, span limits, environment variables, and the licensing boundary.
---

# SDR Panadapter Scope

RigPlane can drive the spectrum display (`/api/v1/scope`) from a
software-defined radio instead of the radio's built-in scope: a panadapter
that follows the VFO as you tune, freezes while you transmit, and falls back
to the hardware scope (or the audio FFT) if the SDR stops producing frames.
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

With `--sdr-device` given, the spectrum display prefers the SDR while its
frames flow. `--scope-source` (`auto`/`hardware`/`sdr`/`audio_fft`) picks the
source explicitly; the default `auto` uses the SDR when configured, else the
radio's hardware scope, else the audio FFT.

## Saved IQ selection

Both `station` and `web` accept `--iq-source JSON` as one argument:

```bash
rigplane station --iq-source '{"kind":"soapy","params":{"device_args":"driver=remote,remote=127.0.0.1","sample_rate_hz":2400000}}'
```

The object must contain exactly `kind` and `params`; Core validates the
parameters with `runtime.py: parse_iq_source_spec`. Invalid JSON, unknown kinds
and invalid parameters are argument errors. Do not combine this flag with
`--scope-source` or any `--sdr-*` flag. A saved selection supplies the complete
IQ configuration, without the legacy SDR environment overrides.

The selection uses the existing scope hub and controller, including the
`sdr.reasonCode` / `sdr.lastError` failure status. The parser contract, shared
runtime with fake IQ on IC-705/IC-7300/IC-7610 profiles, and open-failure status
have regression coverage in
`test_station_iq_source.py: test_selection_uses_shared_controller_hub_and_status` and
`test_station_iq_source.py: test_open_failure_retains_reason_and_other_services`.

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

A radio's own LAN IQ can replace a separate SDR: Xiegu UDP carries 48,000 complex samples/s (±24 kHz); the G7250 profile sets centre = VFO + 8 kHz and 40 kHz usable bandwidth from measured data. Startup writes the VFO, so it waits for a settled, known, in-range centre. The receive port has one exclusive owner. A temporary name-resolution failure leaves the source open and silent; resolution retries at the stall interval. Datagrams must fit IPv4 UDP (`samples_per_datagram <= 16376`). No stop/keepalive exists; the radio streams until powered off. The G7250 network port has two modes, HDSDR (this IQ stream) and wfview (network control); the radio offers one at a time, so IQ panorama and network control are not available together. See [Xiegu G7250](radios.md#xiegu-g7250).

## Status in the Web UI state

The public state payload carries a live `sdr` object
(`state_schema.py: SdrStatusPublic`): `state` (`disabled`, `starting`,
`streaming`, `reconnecting`, or `error`),
plus `device`, `sampleRateHz`, `spanHz`, `txFrozen`, `overflowCount` and
`overflowPerMin` (overflows in the last 60 seconds;
`scope_source.py: IqFftSource.overflow_per_min`). The server always sends
`overflowPerMin`; frontend receivers treat it as optional for older servers
(`gen_state_types.py: _REQUIRED_BY_MODEL`).
`engineDegraded` is `"cpu"` when the engine limits FFT resolution or cadence
for CPU, and null otherwise. Support reports carry the engine's plan sizes, tick
timings and degradation state in `scope_pipeline/stats.json`.
`reasonCode` is an `IqFailureReason` value or null (`types.py: IqFailureReason`,
`server.py: WebServer._sdr_status_payload`); `lastError` retains the diagnostic
text for support reports. The banner maps known codes to localized messages
and uses a neutral message for an unfamiliar code. With no code it shows SDR
starting or reconnecting from `state`; the disconnect banner denotes scope
WebSocket transport loss (`SpectrumPanel.svelte: scopeStatusOverlay`).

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

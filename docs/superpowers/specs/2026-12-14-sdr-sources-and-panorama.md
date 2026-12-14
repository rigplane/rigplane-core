# MOR-5509 — Sound-card IQ, openHPSDR, tune-from-panorama, panorama quality

Design for four SDR additions, all generic: no per-device or per-radio
mechanisms; every new IQ source kind is data/descriptor driven through the
existing registry. In-flight prerequisite work (discovery, descriptors,
device identity, failure reasons) is on branch
`codex/MOR-5509-sdr-open-error`; citations against that branch are marked
`(branch)`, the rest are `main`.

## Goal

1. A `soundcard_iq` source kind: stereo audio I/Q from SoftRock-type SDRs
   and radios exposing IQ over USB audio, reusing the existing audio device
   inventory and selection (no second audio picker).
2. An `hpsdr` source kind (openHPSDR protocol 1: Hermes Lite 2, ANAN-10/100
   class, Red Pitaya), receive only, built under the reader-note licence
   process below.
3. Tune the radio from the SDR panorama through the same single tune path
   the radio's own scope uses, with mapping from source facts and the TX
   freeze respected.
4. Panorama quality: the SDR path stops being capped at radio-scope
   resolution (689 px / 20 fps / scale-less bytes) and delivers what the
   SDR and the client's screen/link can show.

## Non-goals

- Transmit support for any new source kind (openHPSDR TX, SoftRock TX).
- openHPSDR protocol 2 (ANAN-7000/8000, Thetis) — later issue.
- IF-tap display remapping (`--sdr-offset-hz` does not implement it today;
  `docs/guide/sdr-panadapter.md:66-68`) — the facts model here is a
  prerequisite, not the feature.
- A second audio device picker, or any audio-pipeline redesign.
- Changes to the radio hardware-scope (CI-V) acquisition path.

## Current state

### IQ acquisition (`src/rigplane/sdr/`, branch unless noted)

- `types.py:86` `IqSourceFacts` — `tuning` (`independent`|`slaved`),
  `center_offset_hz`, `usable_bandwidth_hz`; validated frozen dataclass.
  `types.py:300` `UdpIqSourceSpec` (wire facts for radio-LAN IQ),
  `types.py:292` `SoapySourceSpec`, `types.py:79` `IqSourceError` with the
  `IqFailureReason` enum.
- `protocol.py` — `IqSource` (open/close/facts/tuning/rate/gain/
  `frequency_range_hz`/`on_block`) plus optional capability protocols:
  `IqResolvedSource`, `IqRetuneSource`, `IqStartGuard`, `IqFailureSource`.
  `IqScopeSink` is the FFT surface (`feed`/`set_view_center`/`set_span`/
  `set_tx_active`/`on_frame`).
- `runtime.py:312` `register_source_kind()` — one registry entry per kind:
  factory, `IqSourceDescriptor` (parameter schema), typed `parse`, async
  `discover`. Registered kinds: `soapy`, `xiegu_udp`.
  `runtime.py:377` `discover_iq_sources()` — concurrent provider probes
  under one deadline; unhealthy providers isolated.
  `runtime.py:232` `apply_remote_only_env()` — the Soapy GPL boundary.
  `runtime.py:80` `SPAN_LIMIT_RATIO` (span ≤ 0.6 × sample rate).
- `descriptors.py` — `IqDevicePath` (with `requires_identification`,
  `user_marked`, `physical_id`), `IqKnownPath` ranking, and
  `choose_device_paths()`, which already supports paths surfaced from the
  audio inventory with a user "this is I/Q" mark.
- `controller.py` — `SdrScopeController`: independent sources get view
  shift vs debounced retune (`RETUNE_DEBOUNCE_S = 0.150`, line 27; VFO
  placed at +1/4 of the IQ window to dodge the LO spike); slaved sources
  record `radio VFO + facts.center_offset_hz` immediately; TX freeze with
  `TX_HOLD_S = 0.300` (line 30); range check gates retune and sets
  `frequency_in_range`. `DEFAULT_SPAN_DIVISOR = 4` (line 33).
- `scope_source.py:65-85` `IqFftSource` — hub-facing source `kind =
  "iq_fft"`; fixed `fft_size = 4096`, `native_width = 689`, `fps = 20`;
  owns `device_id`; per-subscription projection is hub-side (it emits one
  full native capture).
- `iq_scope.py` — `IqFftScope`: Blackman-Harris → FFT → dB → EMA average →
  crop → max-hold resample to `pixel_width = 689`; zoom FFT below
  `span < rate/8` (`_ZOOM_GATE_FRAC = 0.125`); levels by
  `AdaptiveLevelMapper()` (`scope/levels.py:93`, `pixel_max = 160`).
- Web wiring (main): `web/server.py:1993-2022` `_register_iq_scope_source`
  builds provider + `SdrScopeController` + `IqFftSource` with all defaults;
  `server.py:2104-2107` feeds radio state; `server.py:2055-2090`
  `_sdr_status_payload` → `state_schema.py:562-573` `SdrStatusPublic`
  (`state`, `device`, `sampleRateHz`, `spanHz`, `txFrozen`,
  `overflowCount`, `lastError`). Branch adds `_serve_iq_devices`
  (`server.py:~5208`, discovery endpoint) and `_publish_iq_status`
  (`server.py:~4002`, diagnostic reclassification).
- Profile-declared radio LAN IQ: `rigs/g7250.toml:88-98` `[iq_lan]`
  (48 000 Hz, offset 8 kHz, usable 40 kHz) parsed as `IqLanSpec`
  (`profiles/rig_loader.py:3170`).

### Scope hub and wire

- `scope/models.py:290-294` — wire `width` is uint16 ≤ 65535, pixels are
  exactly `width` bytes, one uint8 per bin. `models.py:166-167`
  `NativeFrame` carries `db_per_pixel`/`db_floor`, but `ScopeWireFrame`
  has no level fields: the hub drops the dB window at encode time
  (`scope/hub.py:477-493`).
- `scope/hub.py:322-324` — grant width `= min(request.width,
  native_width)`, never upsampled; per-frame regrant at `:427-431`.
  Projection is per subscription (`max_hold`, `hub.py:473`,
  `scope/resample.py`); rate limiting is latest-wins (`hub.py:100-123`).
- `web/protocol.py:139-169` — v2 binary: 56-byte header, source-ID, pixels.
  Branch adds flag `0x04` (device ID, length-prefixed between source ID and
  pixels). Main decoders **reject** unknown flags
  (`web/protocol.py:191` `flags & ~3`; frontend
  `lib/runtime/scope-frame.ts:41` `(flags & ~3) !== 0`); the iq-identity
  spec (`docs/superpowers/specs/2026-12-12-iq-device-identity.md`) already
  rules that unknown message/source/flag values are ignored without
  clearing a live trace — decoder tolerance is in flight, not on main.
- `web/handlers/scope.py:125-134` — only a rising `requestSeq` applies a
  follow width; re-sent subscriptions write nothing.
- Bench: `qa/bench/dogfood/scope_fps.py` requests 1024 px/10 fps and
  2800 px/20 fps concurrently, grants capped at native width, ≥80 % usable
  delivery to pass (`docs/api/scope.md:161-168`).
- Radio scope ceiling: Icom ≤ 689 px/frame (≈ 475 typical), amplitude full
  scale 200/160 profile bytes (`docs/api/scope.md:259-266`).

### Frontend renderer and subscription

- Subscription width = canvas backing width, clamped to 65535
  (`lib/runtime/scope-view.ts:144`); `maxFps` defaults to 20
  (`scope-view.ts:156`; `components/spectrum/SpectrumPanel.svelte:1057`
  hardcodes 20).
- Renderer assumes amplitude 0..80 with a sqrt display curve
  (`lib/renderers/spectrum-renderer.ts:142` `SPECTRUM_AMPLITUDE_MAX`,
  `:216-219`), rescaling only when told `sampleAmplitudeMax ≠ 80`
  (`:207-208`). `SpectrumPanel.svelte:1259` passes 160 for `audio_fft` but
  **80 for `iq_fft`** while the server-side IQ mapper emits 0..160
  (`iq_scope.py:424` uses `AdaptiveLevelMapper()` with the default
  `pixel_max = 160`, `scope/levels.py:93`) — the IQ panorama's top half of
  the byte range saturates the renderer today. Item 4 must fix this with
  real level metadata, not another constant.

### Tune-from-scope path (the existing owner)

- Gesture capture lives in `components/spectrum/SpectrumPanel.svelte`:
  `handleTune` (:1555), wheel (:1564), drag start/move/end
  (:1581-1694); a release under `DRAG_THRESHOLD_PX = 5` (:1603) resolves as
  click-to-tune through the current visual viewport; a longer drag pans and
  tunes as `drag`.
- All of these call `vfoHandlers.onFreqChange(freqHz, receiver, kind)` —
  the single owner of "tune from scope":
  `lib/runtime/commands/panel-commands.ts:1506` — which forwards absolute
  targets to the tuning accumulator
  (`lib/runtime/commands/tuning-accumulator.ts:111`, 60 ms paced emit,
  line 5) that dispatches the `set_vfo_freq` radio intent over the control
  channel. Waterfall tap, EiBi spot click and QSY recall enter through the
  same handler.
- TX gating: gestures check the managed-TX snapshot
  (`SpectrumPanel.svelte:212-223`) and render the TX overlay (:1994);
  frequency writes during TX are refused by the same managed-TX authority
  that gates every other frequency command. The SDR-side TX freeze is
  display-only (`SdrScopeController`; status `txFrozen`,
  `server.py:2085`).

### Audio inventory (to be reused, not duplicated)

- PortAudio enumeration `audio/_portaudio_enum.py:107`; topology pairing
  and candidate identity `audio/_usb_pairing.py`; public candidate shape
  `state_schema.py:419-427` `AudioDeviceCandidatePublic` (`stableId`,
  `displayName`, `direction`, `hostApi`, `portAudioIndex`, `nearRadio`).
  The IQ discovery layer already consumes externally supplied paths
  (`extra_paths`, `sdr/runtime.py:377`) and marks paths that need a user
  identification decision (`descriptors.py` `requires_identification` /
  `user_marked`).

## Quality requirements (owner, 2026-12-14)

Three owner-set quality rules for the SDR path. They are requirements,
not options; the slices below implement them and the test plan proves
them.

1. **Resolution follows the view.** Narrowing the view narrows the bin
   width with it: decimate around the view centre and lengthen the FFT,
   so a ±50 kHz view shows as many bins as the full span. Maximum
   panorama quality at every span — implemented in the Item 4 FFT/bin
   plan.
2. **The > 2 MS/s limit is measured, not assumed.** On the bench host
   itself, with a local client (no tunnel), at 2, 6 and 10 MS/s, find
   where the chain breaks: SDR read, FFT, wire v2 frame size, WS send,
   browser. The radio-scope ceiling (689 px / 20 fps) never applies to
   an SDR source. Every run's numbers go into the PR receipts —
   implemented in the Item 4 CPU guard and the bench test plan.
3. **Centre offset is stated.** Panorama centre = tuned frequency −
   span/4, and the tuned-frequency marker is shown at the VFO. Formula
   and marker behaviour are stated in Item 3.

## Design

Wire-format rule for everything below: **receivers tolerate unknown
fields, senders are strict.** Decoders ignore unknown flags/message values
without clearing a live trace (the in-flight iq-identity rule); the server
never emits a flag or field it does not fully define, and every defined
extension is present on every frame that sets its flag.

### Item 1 — `soundcard_iq` source kind

**Data model.** New spec in `sdr/types.py` (next to `UdpIqSourceSpec`):

```
SoundcardIqSourceSpec(
    device_stable_id: str,      # the audio inventory's stableId — one identity
    sample_rate_hz: int,        # 44.1k..384k, validated > 0
    channel_map: Literal["lr_iq", "lr_qi"],   # which channel is I
    lo_mode: Literal["fixed", "slaved_if"],
    lo_hz: int,                 # fixed-LO centre, or IF offset base
    center_offset_hz: int,      # slaved_if only: capture centre − radio VFO
    usable_bandwidth_hz: int | None,
    kind: "soundcard_iq",
)
```

The descriptor (`IqSourceDescriptor`) lists these as typed `IqParameter`s;
`parse` builds the frozen spec; both register through the existing
`register_source_kind()` — no new mechanism. Facts derived from data, not
branches: `slaved_if` → `IqSourceFacts(tuning="slaved",
center_offset_hz=…, usable_bandwidth_hz=…)` exactly like `xiegu_udp`;
`fixed` → `tuning="independent"` plus one contract addition below.

**Fixed-LO fact.** A SoftRock cannot be retuned; the independent-source
controller would keep trying to retune it and mark the VFO out of range.
Add one optional field to `IqSourceFacts`: `fixed_center_hz: int | None =
None`. When set, `SdrScopeController` never calls `set_center_freq`, treats
the window `fixed_center_hz ± usable_bandwidth_hz/2` as the capture
geometry, and only view-shifts; out-of-window VFOs set
`frequency_in_range = False` exactly like a range miss today. This is
generic data (any future fixed-LO source uses it), not a per-device
branch.

**Layering.** `sdr/` may not import `audio/` (import-linter
`independence-mid`, `sdr/LAYER.md`). The PCM acquisition therefore lives in
`audio/soundcard_iq_source.py`, implementing `IqSource` **structurally**
(runtime-checkable Protocol — no import needed) on top of the existing
PortAudio capture/enumeration path, converting stereo int16/int24/int32/
float32 blocks to `complex64` `IqBlock`s with DC removal. The web wiring
(the composition root, `web/server.py`) registers the kind: factory → the
audio-side class, discover → a probe that lists candidates **from the
existing audio inventory** (`audio/_portaudio_enum.py`, pairing identity
from `audio/_usb_pairing.py`) instead of a second enumeration.

**Selection reuse.** Discovery emits `IqDevicePath` rows whose
`physical_id` and params carry the audio endpoint's existing `stableId`;
the SDR picker row and the audio picker row are the same device identity.
Devices the known-path table does not recognise arrive with
`requires_identification = True`; the existing `user_marked` flow
(`descriptors.py: choose_device_paths`) lets the user mark "this is an I/Q
device" once — that is the identification UI, not a new picker.
Stereophony and sample-format capability are probed through the same
capture contract the audio RX path uses; a device that cannot do stereo or
is held by the audio session reports `busy`/unavailable through the
existing failure classification, never a second opinion.

### Item 2 — `hpsdr` source kind (receive only) + licence process

**Data model.** `HpsdrSourceSpec(host, port=1024, sample_rate_hz ∈
{48000, 96000, 192000, 384000}, protocol_version=1, kind="hpsdr")`, frozen
and validated like `UdpIqSourceSpec`. Facts: `tuning="independent"`,
`center_offset_hz=0`, `usable_bandwidth_hz=None` (full rate; the span
guard already applies). The source implements `IqSource` (C&C frequency
writes in `set_center_freq`) and, because the radio's own TX mute of the
SDR is the operator's problem, the existing controller TX freeze covers
display. Discovery: UDP broadcast probe on the protocol-1 discovery port,
answers parsed into `IqDevicePath` with `physical_id` from the device's
reported identity (MAC/board id per the note), under the existing
`discover_iq_sources` deadline.

**Licence process (owner rule: «не используем, но подсматриваем», MIT
purity, standing 2026-11-16 rule).** GPL reference implementations may be
read only by **one dedicated reader session**; builders never open GPL
sources.

- **Reader session** (does nothing else in that session): reads only the
  enumerated GPL files — the protocol-1 receive path of `pihpsdr`
  (GPL-3.0) and `Thetis` (GPL-3.0), and the Hermes Lite 2 gateware
  register/C&C definitions (GPL-3.0). The Red Pitaya HPSDR server
  (Pavel Demin's `sdr-transceiver-hpsdr`) is **believed MIT** — the reader
  verifies the licence file first; if MIT it is moved to the "builders may
  read" list, if GPL it stays reader-only.
- **The note** the reader produces, in its own words, lives at
  `docs/internals/hpsdr-p1-behaviour-notes.md` with a provenance header
  (what was read, version/commit, date). Required sections:
  1. transport and discovery (ports, broadcast semantics, timeouts);
  2. packet layouts as byte-offset tables (discovery, general/C&C,
     IQ data datagrams) with endianness;
  3. sequence numbers and counters (per-flow sequence bases, wrap,
     loss detection);
  4. timing behaviour (start/stop handshake, keepalive/watchdog
     expectations, observed frame cadence per sample rate);
  5. sample format (bit depth, I/Q ordering, scaling to full scale,
     DC/LO artefacts);
  6. the exact C&C subset RigPlane writes (RX frequency, sample rate,
     AGC/attn if needed) and their byte encodings;
  7. hardware quirks per family (Hermes Lite 2 vs ANAN-10/100 class vs
     Red Pitaya), each marked with its evidence source;
  8. discrepancies found between the published spec and the read
     implementations.
- **Published specs** (builders may read these freely): the openHPSDR
  "Metis" protocol document ("The HPSDR Ethernet Protocol", John Melton
  G0ORX/N6LYT, protocol 1) and the Hermes-Lite 2 protocol description
  published with the HL2 documentation (Steve Haynal KF7O). The reader
  note must resolve exact document titles/URLs/versions in its provenance
  section; the PR names them.
- **Builders** implement only from the note plus those published specs.
  Nothing is copied — no code, no constants tables pasted from GPL files;
  numbers (ports, offsets, rates) are facts and appear in the note as
  tables, not code.
- **Verifier**: the independent PR reviewer checks the note covers
  sections 1-8 and that the implementation cites note section numbers;
  the PR body states where every behaviour came from ("discovery cadence:
  note §4, from pihpsdr reading" / "packet layout: Metis protocol
  document vX.Y").

**Receive-only boundary.** No TX C&C is implemented or exposed; the spec
has no TX fields. Unknown C&C responses are logged and ignored.

### Item 3 — tune the radio from the SDR panorama

**Single owner.** The owner of "tune from scope" is and stays
`panel-commands.ts: makeVfoHandlers().onFreqChange` (:1506) →
`tuning-accumulator.ts` → `set_vfo_freq` intent. The SDR panorama adds no
new tune path, no server round trip, no second gesture engine: it feeds
the same handler through the same `SpectrumPanel` gesture code that the
radio scope uses today (`handleTune` :1555, drag :1653).

**Contract between panorama and tune path.** The panorama contributes
exactly one input: an absolute integer RF Hz computed from the granted
view geometry (`startHz`, `endHz` in the wire frame, already RF-labelled
server-side — `IqFftScope` emits RF frequencies; ppm/offset/inversion are
applied before encoding). The handler owns authority checks, receiver
selection, kind (`jump`/`drag`), pacing, and failure surfacing. The
panorama must never write the SDR centre itself.

**Source facts in the mapping.**
- Independent source (RTL-SDR): wire frames are already RF; the click maps
  pixel→RF linearly over the granted view. After the radio retunes, the
  controller moves the SDR centre debounced (:27) and the panorama follows
  — same as today.
- Slaved source (`xiegu_udp`, `soundcard_iq` in `slaved_if`): the SDR
  window is `VFO + center_offset_hz`; frames are RF-labelled, so the same
  pixel→RF map holds; the controller re-centres the source when the VFO
  command lands. No client-side offset math — the client must NOT learn
  the offset; it would double-apply.
- Inverted spectrum: applied server-side at capture (`invert_spectrum`),
  so wire frames always carry ascending RF; the client never mirrors.
- Usable bandwidth: `IqFftSource.coverage_for` (branch `scope_source.py`)
  currently reports centre ± sample_rate/2; it must intersect with
  `facts.usable_bandwidth_hz` around the true display centre (G7250: 40 of
  48 kHz) so a click outside the covered band is refused with the "no
  coverage" hint instead of tuning from stretched edge data (the hub
  already marks uncovered columns, `docs/api/scope.md:127-128`).

**Centre offset and marker (owner rule 3).** The display geometry is
stated, not implied: panorama centre = tuned frequency − span/4 (the
controller's +1/4 VFO placement that dodges the LO spike). The
tuned-frequency marker is drawn at the VFO — off-centre by span/4 — and
stays pinned to the tuned frequency while the window recentres around
it; if the VFO moves outside the granted window, the marker clamps to
the nearest edge with the existing out-of-range signalling, it never
disappears silently.

**TX freeze respected.** Gestures route through the existing managed-TX
gate (`SpectrumPanel.svelte:212-223`); during TX the panorama shows the TX
overlay and accepts no tune — identical to the radio scope. The SDR
display freeze (`txFrozen`) stays display-only and never blocks commands
by itself.

**Failure modes shown to the user** (all existing surfaces, pinned by
tests): click outside granted coverage → no command, transient hint;
source stale/`reconnecting` → status badge, gestures follow
`scopeGestureBlocked` rules as for radio scope; radio write refused → the
standard intent-failure surface; VFO outside the SDR range (independent)
→ frame `out_of_range` plus status, tune still allowed (the radio tunes;
the panorama honestly says it cannot see there); TX → TX overlay, no
command.

### Item 4 — panorama quality

**Caps found today (what must change):**

| Cap | Where | Today | Change |
|---|---|---|---|
| Native px per frame | `scope_source.py:72` (branch) | constant 689 (Icom-shaped) | derive from FFT plan, below |
| FFT size | `scope_source.py:71` | constant 4096 regardless of rate | derive from sample rate |
| Frame rate | `scope_source.py:73`; `SpectrumPanel.svelte:1057` | 20 fps both ends | raise source `max_fps`; client stays negotiated |
| Level quantisation | `web/protocol.py:144-169`; `spectrum-renderer.ts:142` | uint8/bin, no dB window on wire; renderer assumes 0..80 (IQ emits 0..160) | v2 levels extension (flag `0x08`) |
| Width ceiling | `scope/models.py:290` | 65535 (wire uint16) | unchanged — sufficient |
| Grant rule | `scope/hub.py:322-324` | `min(request, native)`, no upsample | unchanged — per-subscription projection already gives a Tower/remote client its reduced view |

**FFT/bin plan (server, `IqFftSource` + `IqFftScope`).** FFT size derived
from sample rate: `fft_size = next_pow2(clamp(sample_rate_hz / 64, 4096,
32768))` — 4096 at ≤ 256 kHz (Xiegu 48 kHz: ~12 Hz/bin), 32768 at
2.4 Msps (~73 Hz/bin). Native width = usable bins of the full capture =
`fft_size` (complex FFT bins span the full complex rate), capped at
65535; the hub's unchanged `min(request.width, native)` grant keeps a
phone at its backing width and lets a desktop pull full resolution. The
radio-scope ceiling never applies to an SDR source (owner rule 2). Bin
width follows the view (owner rule 1): as the granted span narrows, the
chain decimates around the view centre and lengthens the FFT, so a
±50 kHz view is rendered with as many bins as the full span — the
existing zoom-FFT path generalises into this rule instead of staying a
special gate at `rate/8`; the crop path stops throwing bins away at the
689 resample. CPU guard: the zoom chains measured
1.5-1.8 ms/tick at 2.4 Msps (see `_ZOOM_GATE_FRAC` notes in
`iq_scope.py`); the sizing constant must be validated on the Pi-class
bench before merge. The usable limit above 2 MS/s is found by
measurement, not assumed (owner rule 2): on the bench host itself, with
a local client (no tunnel), at 2, 6 and 10 MS/s, each stage is
instrumented — SDR read, FFT, wire v2 frame size, WS send, browser —
until the breaking stage is found; every run's numbers go into the PR
receipts.

**Frame rate.** Source worker `fps` and `SourceCapabilities.max_fps`
become a sizing input (default 30); the client's `maxFps` request and the
hub's latest-wins limiter (`hub.py:100-123`) do the rest, so a weak link
self-limits exactly as today. `SpectrumPanel.svelte:1057` stops hardcoding
20 and requests from display capability (frame budget), capped by grant.

**Levels on the wire.** New v2 extension flag `0x08` "levels": between the
device-identity block and pixels, two little-endian float32:
`db_floor`, `db_per_pixel` (the `NativeFrame` fields the hub drops today,
`scope/models.py:166-167`). Senders set the flag only when both values are
finite; receivers without support ignore the flag (tolerance, in flight).
The renderer uses the metadata for absolute dB gridlines and correct
scaling, replacing the 0..80/0..160 guess; fallback without the flag is
the current behaviour. Levels remain relative (docs must say so, as the
summary endpoint does in `docs/api/scope.md:197-202`).

**Ownership table**

| Behaviour | Owner module | Callers |
|---|---|---|
| IQ source contracts, specs, facts | `sdr/types.py`, `sdr/protocol.py` | every source, controller, web wiring |
| Kind registry, spec parse, discovery orchestration | `sdr/runtime.py` | `web/server.py` (`_serve_iq_devices`, `_register_iq_scope_source`) |
| Device-path ranking, user marks | `sdr/descriptors.py` | `sdr/runtime.py` discovery |
| Soapy acquisition | `sdr/soapy_source.py` | factory in `sdr/runtime.py` |
| Radio-LAN UDP acquisition | `sdr/xiegu_udp_source.py` | factory in `sdr/runtime.py` |
| Sound-card PCM acquisition | `audio/soundcard_iq_source.py` (new) | factory registered from `web/server.py` |
| openHPSDR acquisition | `sdr/hpsdr_source.py` (new, from the note) | factory in `sdr/runtime.py` |
| Audio device inventory & identity | `audio/_portaudio_enum.py`, `audio/_usb_pairing.py` | audio session; sound-card discovery probe |
| VFO follow, retune, TX freeze, fixed-centre | `sdr/controller.py` | `IqFftSource` composition |
| FFT, zoom, level mapping | `sdr/iq_scope.py`, `scope/levels.py` | `IqFftSource` |
| Per-subscription projection, grants, rate limiting | `scope/hub.py` | `web/handlers/scope.py` |
| Wire v2 encode/decode, extensions | `web/protocol.py`; frontend `lib/runtime/scope-frame.ts` | hub encoder; frontend ingress |
| Tune from any scope surface | `lib/runtime/commands/panel-commands.ts` (`onFreqChange`) | `SpectrumPanel.svelte`, waterfall, EiBi, media keys |
| Gesture→Hz mapping | `components/spectrum/SpectrumPanel.svelte` | pointer/wheel handlers |
| Renderer amplitude mapping | `lib/renderers/spectrum-renderer.ts` | spectrum/waterfall canvases |

## Sequencing and slices (each < 900 product lines)

1. **PR-1 — wire tolerance + levels extension.** Decoders tolerate
   unknown flags (backend `web/protocol.py`, frontend `scope-frame.ts`);
   `ScopeWireFrame` gains optional level fields; hub encodes flag `0x08`
   when the native frame carries them; renderer consumes, fallback intact;
   golden fixtures updated. Depends on: nothing (iq-identity PR2 landing
   first is assumed; this PR extends the same flags byte).
2. **PR-2 — panorama quality.** Sizing rules in `IqFftSource`/`IqFftScope`
   (FFT size, native width, fps from sample rate), capabilities update,
   `coverage_for` usable-bandwidth fix (needed by item 3), bench profile
   extension. Depends on PR-1 (levels already flow for new widths).
3. **PR-3 — tune from the SDR panorama.** Frontend: coverage-aware click
   refusal, gesture gating tests, remove any IQ-specific tune asymmetry;
   state/capabilities exposure of the minimal facts the panel needs
   (coverage already on wire). Depends on PR-2's coverage fix. Small
   (~300-400 lines).
4. **PR-4 — `soundcard_iq` kind.** `fixed_center_hz` fact + controller
   rule, spec + descriptor + parse, `audio/soundcard_iq_source.py`,
   registration from web wiring, discovery from the audio inventory,
   strict fake + contract tests. Independent of PR-1..3.
5. **PR-5a — HPSDR reader note** (docs-only: the note at
   `docs/internals/hpsdr-p1-behaviour-notes.md`, its provenance, the
   process statement in the PR body). Then **PR-5b — `hpsdr` kind**:
   spec, descriptor, discovery probe, source, strict fake replaying
   note-derived datagrams. Depends on PR-5a and the PR2 discovery
   machinery.

Dependencies between slices are one-directional as listed; PR-4 and
PR-5a/5b may run in parallel with PR-1..3.

## Test plan

- **Strict fakes from producer types (the Soapy Kwargs lesson).** The
  in-flight fix `13e86b00c7` exists because a fake accepted a `Kwargs`
  constructor the real binding does not have, hiding a bug until
  hardware. Fakes here are built from the same typed contracts as the
  producers: the sound-card fake negotiates through the same
  format/rate/channel validation as the real capture binding and rejects
  what it rejects; the HPSDR fake replays byte-exact datagram layouts
  from the note (including sequence wrap, gaps and unknown C&C), not a
  convenient superset. A fake never invents constructor surface the real
  binding lacks — asserted by contract tests that drive both fake and
  real-parser paths through `parse_iq_source_spec`.
- **Contract tests.** Spec parse round-trips and unknown-kind rejection
  (`sdr/runtime.py:356`); `fixed_center_hz` controller behaviour
  (view-shift only, out-of-window → `frequency_in_range = False`);
  coverage intersect for slaved sources; hub projection at native width
  > 4096 with `min()` grant intact; tolerance: fixtures with flags
  `0x04`/`0x08` and unknown flags fed to decoders — live trace retained
  (iq-identity rule).
- **Wire goldens.** New fixtures for the levels extension; old fixtures
  unchanged (senders strict — no flag without full fields).
- **Frontend (Vitest).** Parser tolerance and level parsing; renderer
  with and without level metadata; click/drag mapping refusal outside
  coverage; gesture blocked during TX.
- **Bench (real-client checks).** Extend `qa/bench/dogfood/scope_fps.py`
  with a high-resolution local profile (e.g. 2800 px/30 fps alongside the
  existing 1024 px/10 fps), still ≥ 80 % usable delivery
  (`docs/api/scope.md:161-168`); run against the simulator on the mini
  (Python 3.11/3.13 + Vitest per the MOR-5509 validation rule). CPU
  sample of the new FFT sizes on the slowest supported host. Measured
  limit above 2 MS/s (owner rule 2): run at 2, 6 and 10 MS/s on the
  bench host itself with a local client (no tunnel), instrumenting SDR
  read, FFT, wire v2 frame size, WS send and browser render until the
  breaking stage is found; the numbers of every run are pasted into the
  PR receipts.
- **Hardware validation.** SoftRock-class device, one USB-audio-IQ radio,
  and one Hermes Lite 2 are marked requiring human/hardware validation in
  their PRs (AGENTS.md rule); CI never implies it.

## Risks

- **Licence process breach** (a builder opens GPL source, or the note
  paraphrases code). Mitigation: the process section above is part of the
  PR contract; the reviewer checks provenance; the reader session is
  separate and named in the PR.
- **Clock identity**: a sound-card IQ source shares no clock with the
  radio; ppm error of the audio clock shifts the map. Accept and document
  (panorama use), expose the existing ppm-style correction only if the
  note/hardware shows it matters.
- **Fixed-LO UX**: the panorama does not follow the VFO outside the fixed
  window; mitigated by `frequency_in_range` signalling, must be
  documented in the guide.
- **Renderer amplitude mismatch** (IQ emits 0..160, renderer assumes 80,
  `SpectrumPanel.svelte:1259`) — resolved by wire levels in PR-1; until
  then do not "fix" it with another constant.
- **openHPSDR discovery collisions**: UDP discovery/port conflicts with
  other SDR software; single-owner port handling and the existing
  `device_busy` classification apply.
- **Bandwidth/CPU at high fps and width**: mitigated by per-subscription
  projection and `maxFps` negotiation; verified by the extended bench on
  the Pi-class host before merge.
- **`65535` wire width ceiling**: native width is capped there; no
  realistic screen needs more; documented, not changed.

## Open questions (decision cards)

1. **Fixed-LO representation.** Add `fixed_center_hz` to `IqSourceFacts`
   (one new nullable field, controller rule above) — or overload
   `frequency_range_hz() == (x, x)` to mean fixed? The first is explicit;
   the second changes no contract but hides semantics in a degenerate
   range. Recommend the field.
2. **openHPSDR first slice scope.** Hermes Lite 2 only, or all
   protocol-1 devices (HL2 + ANAN-10/100 class + Red Pitaya) in PR-5b?
   HL2-only shrinks the note's quirks section and the validation matrix;
   all-P1 costs one more quirks section but avoids a second discovery
   pass later. Owner picks the validation budget.
3. **Link-class input to quality.** Keep pure client-declared
   width/`maxFps` negotiation (a Tower/remote client asks less and the
   hub grants less — existing machinery), or add a server-side
   link-class hint that caps grants? Recommend keeping client-declared;
   the hint is a new authority nobody owns today.

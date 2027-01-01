---
robots: noindex, follow
---

# Public API Surface

This page defines the **officially supported** public API of `rigplane`. Use these exports for stable, documented behavior. Other symbols re-exported from `rigplane` are available for advanced or legacy use; the Advanced / implementation detail families are Tier 2 (best-effort) — see Stability tiers below.

## Supported exports (recommended)

### Radio connection and control

| Symbol | Description |
|--------|-------------|
| `create_radio` | Factory for backend-neutral radio instances (LAN or serial). **Preferred entry point.** |
| `Radio` | Protocol for radio control; use with `create_radio()` for type-safe, backend-agnostic code. |
| `IcomRadio` | Legacy LAN-specific class; use for direct IC-7610 LAN control or when migrating from older code. |
| `LanBackendConfig`, `SerialBackendConfig`, `BackendConfig` | Backend configuration for `create_radio()`. |
| `RadioState` | Radio state snapshot. Its component types `ReceiverState` and `ScopeControlsState` are not re-exported from `rigplane`; import them from `rigplane.core.radio_state`. |
| `RadioProfile`, `get_radio_profile`, `resolve_radio_profile` | Model/profile resolution. |
| `RADIOS`, `RadioModel`, `get_civ_addr` | Radio model registry and CI-V address lookup. |

### Capability protocols (for type narrowing)

| Symbol | Description |
|--------|-------------|
| `AudioCapable` | Protocol for radios that support audio streaming (legacy `*_opus`/`*_pcm` surface; permanent back-compat shims). |
| `AudioTransport` | Codec/transport-neutral audio protocol (new, MOR-532): format descriptors (`audio_codec`, `audio_tx_codec`, `audio_sample_rate`, `audio_duplex_mode`) plus `start_rx`/`stop_rx`/`start_tx`/`push_tx`/`stop_tx`. Backends implement it in later MOR-532 steps. |
| `ScopeCapable` | Protocol for radios that support scope/waterfall. |
| `DualReceiverCapable` | Protocol for dual-receiver (MAIN/SUB) support. |
| `LevelsCapable` | Protocol for setting receiver levels: AF, RF gain, squelch. |
| `MetersCapable` | Protocol for read-only meters: S-meter, SWR, TX power. |
| `PowerControlCapable` | Protocol for power on/off and TX power level control. Includes `native_power_unit: Literal["raw_255", "watts"]` so callers can dispatch wire-level scale (Icom CI-V vs Yaesu CAT) without backend-string discriminators. |
| `StateNotifyCapable` | Protocol for state-change and reconnect callbacks (server integration). |

**Note:** The core `Radio` protocol no longer includes meter, level, power, or state-notify methods; those live on the capability protocols above. Use `isinstance(radio, MetersCapable)` (etc.) before calling them.

### Hamlib-assisted discovery

| Symbol | Description |
|--------|-------------|
| `build_hamlib_discovery_payload` | Build the stable Hamlib-assisted discovery JSON payload (`rigplane.discovery.hamlib.v1` schema). Promoted from internal `rigplane.cli` to public API in MOR-911. Canonical import: `from rigplane.backends.discovery import build_hamlib_discovery_payload` or `from rigplane import build_hamlib_discovery_payload`. |
| `HamlibValidationPayload` | TypedDict of the `validation` object `build_hamlib_discovery_payload` emits under `hamlib.validation` when endpoints were probed: the read-only probe's facts, reported and not reconciled — `status`, `frequencyReadable`, `modeReadable`, `identityEvidence`, `audit`, `reportedModel` (the model number the endpoint gave, or `null`), `answered` (whether any read came back). Nested entries are `HamlibReportedModel` and `HamlibAuditPayload`. Canonical import: `from rigplane.backends.discovery import HamlibValidationPayload`. |

### LAN radio discovery

| Symbol | Description |
|--------|-------------|
| `probe_lan_radio` | Unicast "Are You There" liveness probe for one known Icom LAN radio: retransmits the discovery handshake to one host and UDP control port for up to `timeout` seconds and returns `True` on the first "I Am Here", `False` on timeout or when the OS reports the host unreachable (never raises for an unreachable host). By default it sends nothing back. With the keyword-only `holds_no_session=True` (MOR-6784) the caller states that it holds no session with the radio, and the probe then says goodbye to the radio with a DISCONNECT from the same socket, carrying the probe's sender id and the radio's own id: some radios serve only the host whose "Are You There" they answered last until it says goodbye. The radio takes that goodbye as the end of the whole session the caller's computer holds with it, whatever sender id the packet carries; that is why the default sends nothing, and why `True` still ends a session another program on the same computer holds — pass it only when nothing else on this computer is connected to the radio. That has to hold for the whole call, so do not connect while the probe runs. Only a reply from the probed address gets the probe's goodbye. Use it to fail fast on an unreachable saved radio instead of connecting with TCP — the control port is UDP-only and a reachable radio may drop a TCP SYN. Canonical import: `from rigplane.backends.discovery import probe_lan_radio` or `from rigplane import probe_lan_radio`. |

### Session lifecycle (v2.11+)

Unified radio session lifecycle controller and associated types.  These symbols
are **contract-grade Tier 1** — designed as the stable cross-boundary API
between `rigplane-core` and `rigplane-pro` (decision D6,
`docs/architecture/2026-06-22-radio-session-lifecycle.md`).  See [Version and
compatibility implications](#session-lifecycle-version-and-compatibility) below.

| Symbol | Description |
|--------|-------------|
| `RadioSessionLifecycle` | `Protocol` / interface for the resident radio session lifecycle controller.  Owns the full connect / disconnect / scan / recover policy.  Exposes `scan()`, `connect()`, `disconnect()`, `soft_reconnect()`, `state`, `status`, `add_event_listener()`, `remove_event_listener()`, and the async context-manager protocol. |
| `LifecycleState` | 7-member `str` enum: `DISCONNECTED`, `SCANNING`, `CONNECTING`, `COOLDOWN`, `CONNECTED`, `RECOVERING`, `CLOSING`.  String values are stable and may be serialised (e.g. to JSON). |
| `LifecycleEvent` | Frozen dataclass carrying one state-transition event (fields: `from_state`, `to_state`, `reason`, `cooldown_remaining_s`, `recovery_attempt`, `recovery_max`).  Emitted to listeners on every transition. |
| `LifecycleStatus` | Frozen dataclass point-in-time snapshot for UI rendering (fields: `state`, `last_error`, `cooldown_remaining_s`, `cooldown_total_s`, `recovery_attempt`, `recovery_max`, `connecting_elapsed_s`). |
| `LifecycleErrorReason` | `str` enum of structured cause codes: `NONE`, `AUTH_CREDENTIALS`, `SESSION_BUSY_REJECT`, `SESSION_NOT_READY`, `DATA_WATCHDOG_STALL`, `CONTROL_LOSS`, `RECOVERY_EXHAUSTED`, `CANCELLED`. |
| `RadioPresence` | Frozen dataclass returned by `scan()` (fields: `host: str`, `remote_id: int`). |

Canonical import:

```python
from rigplane import (
    RadioSessionLifecycle,
    LifecycleState,
    LifecycleStatus,
    LifecycleEvent,
    LifecycleErrorReason,
    RadioPresence,
)
```

Or from the submodule:

```python
from rigplane.runtime.session_lifecycle import RadioSessionLifecycle, LifecycleState
```

### Start-up abort reason codes (Tier 1)

| Symbol | Description |
|--------|-------------|
| `StartupAbortReason` | Closed `str` enum of start-up abort causes (`critical_path_unanswered`, `declared_read_refused`, `declared_read_malformed`, `declared_read_timeout`, `radio_not_ready`, `radio_not_fully_ready`). See [web.md](web.md) (start-up abort reason codes). |
| `parse_startup_abort_reason` | Extract the code from an exit-detail string; `None` when absent or unknown. |

Canonical import:

```python
from rigplane import StartupAbortReason, parse_startup_abort_reason
```

Or from the submodule:

```python
from rigplane.startup_abort import StartupAbortReason, parse_startup_abort_reason
```

### Exceptions

| Symbol | Description |
|--------|-------------|
| `RigplaneError` | Base exception. |
| `ConnectionError`, `AuthenticationError`, `CommandError`, `TimeoutError` | Connection and command errors. When catching timeouts, use `rigplane.exceptions.TimeoutError` explicitly; distinguish from `asyncio.TimeoutError` if needed (see [exceptions](exceptions.md)). |
| `AudioError`, `AudioCodecBackendError`, `AudioFormatError`, `AudioTranscodeError` | Audio-related errors. |

### Sync wrapper and utilities

| Symbol | Description |
|--------|-------------|
| `rigplane.sync.IcomRadio` | Synchronous wrapper; use `from rigplane.sync import IcomRadio` for blocking API. |

### Common types

| Symbol | Description |
|--------|-------------|
| `__version__` | Package version string. |
| `PacketType`, `Mode`, `AudioCodec`, `CivFrame`, `PacketHeader` | Types used in API signatures. |
| `HEADER_SIZE`, `bcd_encode`, `bcd_decode`, `get_audio_capabilities` | Low-level helpers used by supported APIs. |

---

## Advanced / implementation detail

The following are re-exported for power users, scripts, or compatibility. Prefer the supported API above when possible.

- **Transport**: `IcomTransport`, `ConnectionState`, `RadioConnectionState` — connection lifecycle and state.
- **Protocol**: `parse_header`, `serialize_header`, `identify_packet_type` — packet parsing.
- **Auth**: `AuthResponse`, `StatusResponse`, `encode_credentials`, `build_login_packet`, `build_conninfo_packet`, `parse_auth_response`, `parse_status_response` — handshake building/parsing.
- **Commands**: Individual CI-V helpers (`get_freq`, `set_freq`, `get_mode`, `set_mode`, scope get/set, etc.), `build_civ_frame`, `parse_civ_frame`, `IC_7610_ADDR`, `CONTROLLER_ADDR`, `RECEIVER_MAIN`, `RECEIVER_SUB` — use when you need direct CI-V encoding or custom command flows.
- **Commander**: `IcomCommander`, `Priority` — command queue and priority (used internally by the radio).
- **Audio**: `AudioPacket`, `AudioState`, `AudioStats`, `AudioStream`, `JitterBuffer`, `AUDIO_HEADER_SIZE` — audio pipeline types.
- **Scope**: `ScopeAssembler`, `ScopeFrame` — scope assembly; scope rendering (`SCOPE_THEMES`, `amplitude_to_color`, `render_scope_image`, etc.) when Pillow is available.

**Owner ruling (2026-08-31).** Every family in this section — Transport,
Protocol, Auth, Commands, Commander, Audio, Scope — is **Tier 2
(best-effort)**; see the Stability tiers section below, which repeats
each family's symbols so a reader lands on the tier without visiting
this section. "Advanced / implementation detail" is a plain-language
grouping, not itself a tier. The ruling closes the gap the archived VFO
mechanism audit named as its weakest link
(`.claude/audits/2026-08-30-mechanism-audit-vfo-swap-equalize.md`): this
doc's own claim that "every public symbol in the package belongs to
exactly one tier" left this section's families assigned to none.

When extending the library or writing integration code, prefer importing from the modules that define these symbols (e.g. `rigplane.commands`, `rigplane.transport`) rather than relying on `rigplane` re-exports, so that future narrowing of the top-level `__all__` does not break your code.

---

## Stability tiers

Effective from **v0.19**. Every public symbol in the package belongs to exactly
one tier. The tier governs the breakage policy, the recommended import path,
and whether the symbol is allowed in production code outside its owning
subsystem.

### Tier 1 — Stable

Public API. Breaking changes require a **major version bump**
(semver-strict). Symbols are loaded eagerly by `rigplane/__init__.py` and
available directly via `from rigplane import …`.

**Backend factory and configs**

- `__version__`
- `create_radio`
- `BackendConfig`, `LanBackendConfig`, `SerialBackendConfig`,
  `YaesuCatBackendConfig`, `RigctldBackendConfig`

**Capability protocols (from `rigplane.radio_protocol`)**

- `Radio`
- `LevelsCapable`, `MetersCapable`, `PowerControlCapable`,
  `StateNotifyCapable`
- `AudioCapable`, `CivCommandCapable`, `ModeInfoCapable`, `ScopeCapable`
- `DualReceiverCapable`, `ReceiverBankCapable`, `TransceiverBankCapable`,
  `VfoSlotCapable`
- `StateCacheCapable`, `StatePollable`, `StatePoller`,
  `RigctldRoutable`, `RecoverableConnection`
- `DspControlCapable`, `AntennaControlCapable`, `CwControlCapable`,
  `VoiceControlCapable`
- `SystemControlCapable`, `RepeaterControlCapable`, `RepeaterShiftCapable`,
  `AdvancedControlCapable`
- `RitXitCapable`, `MemoryCapable`
- `SplitCapable` (new in v0.19)
- `UsbAudioCapable` (new in v0.19)
- `AudioTransport` (new in v2.9 — codec-neutral audio surface, MOR-532/MOR-538)

**Exceptions (from `rigplane.exceptions`)**

- `RigplaneError`, `AudioCodecBackendError`, `AudioError`, `AudioFormatError`
- `AudioTranscodeError`, `AuthenticationError`, `CommandError`
- `ConnectionError`, `TimeoutError`

**Public types (from `rigplane.types`)**

- `Mode`, `AudioCodec`, `BreakInMode` (and the other symbols
  currently re-exported from `rigplane.types`)

**Public state types**

- `RadioState`, `RadioProfile`, `VfoSlotState`, `YaesuStateExtension`

**Session lifecycle (from `rigplane.runtime.session_lifecycle`, new in v2.11)**

- `RadioSessionLifecycle` — resident lifecycle controller `Protocol`
- `LifecycleState` — 7-state enum
- `LifecycleEvent` — per-transition event dataclass (D1 observable surface)
- `LifecycleStatus` — point-in-time snapshot dataclass (D1 observable surface)
- `LifecycleErrorReason` — structured cause-code enum
- `RadioPresence` — scan result dataclass

**Start-up abort reason codes (from `rigplane.startup_abort`, new in MOR-4972)**

- `StartupAbortReason` — closed 6-member `str` enum of abort causes
- `parse_startup_abort_reason` — code extractor, `None` when absent/unknown

**Frontend extension host API (Pro-facing)**

The `frontend/src/lib/local-extensions/` module exposes a versioned host API
that downstream products (notably rigplane-pro) inject UI extensions through.
It is a stable Pro-facing contract — treat it as tier 1 in this document.

From `frontend/src/lib/local-extensions/host-api.ts`:

- `LOCAL_EXTENSION_HOST_API_VERSION` (numeric constant, currently `3`)
- `RadioStateSubscriber` (type)
- `LocalExtensionHostApiV2` (interface)
- `LocalExtensionHostApiV3` (interface)
- `LocalExtensionHostDependencies` (interface)
- `LocalExtensionRegistration` (interface)
- `LocalExtensionHostWindow` (interface)
- `createLocalExtensionHostApi` (function)
- `createDefaultLocalExtensionHostApi` (function)
- `installLocalExtensionHostApi` (function)

From `frontend/src/lib/local-extensions/manifest.ts`:

- `LOCAL_EXTENSION_MANIFEST_URL` (constant)
- `LOCAL_EXTENSION_MANIFEST_VERSION` (numeric constant, currently `1`)
- `LOCAL_EXTENSION_HOST_API_VERSION` (string version, currently `"3.0"`,
  mirrors the numeric constant in `host-api.ts`)
- `LocalExtensionMount` (type)
- `LocalExtensionDescriptor` (interface)
- `LocalExtensionManifest` (interface)
- `LoadManifestOptions` (interface)
- `parseLocalExtensionManifest` (function)
- `loadLocalExtensionManifest` (function)

**Host 3 migration.** The manifest schema remains `version: 1`, and explicit
`host_api: "2.0"` and `"3.0"` are accepted. `parseLocalExtensionManifest` rejects omitted,
`"1.0"`, malformed and unsupported host declarations. Migrate extension
commands before declaring the new version. `installLocalExtensionHostApi`
exposes the same v3 object through `window.rigplaneExtensionHost` and its
deprecated naming alias; see the [migration guide](../migrate.md) for the
alias spelling. The alias does not provide v1 behavior.

Host v3 retains every v2 member and command acceptance meaning. It adds
`connect()`, `disconnect()`, `setRadioPower(on)`, `openRadioControls()`,
`getLayouts()`, `setLayout(id)`, `getThemes()`, `setTheme(id)`,
`getHostSnapshot()`, `subscribeHostSnapshot(handler)`, `getListening()`,
`setListeningMode(mode)`, `setListeningLevel(level)`, and
`subscribeListening(handler)`. Subscriptions immediately deliver the current
snapshot and return an unsubscribe function. They observe UI changes too.
Connection and power requests open the same in-page confirmation as the UI;
`true` means a UI request was accepted, not confirmed or completed. Power is
refused when unsupported, unknown, already at the requested state, or remote.
Radio Controls opens the layout's controls dialog, or shared radio panels when
the layout has no dialog. Layout/theme setters use
the same workspace/theme writers as the UI; invalid IDs return `false`.
Release layout lists exclude the test layout (`sdr-test`) and the display-only
`dual-sdr-face`, and `setLayout` returns `false` for them; development retains both.

**Added in 3.6.10 (not yet released).** The host snapshot also carries
`radioLinkNotice`: the message about the radio link that the page itself shows
right now, so that an extension does not repeat it. `null` means none is
visible. `switched_off`: the radio looks switched off; `powered_off`: the radio
reports that it is off; `not_connected`: its port did not open; `radio_busy`:
the radio is in use and the page counts down to the next attempt;
`operator_stop`: the operator stopped the attempts (also while "Try again" is
under way). Treat an unknown value as a visible message, and a missing field as an
older version.

Listening snapshots expose `mode` (`local`, `live`, `mute`), `level` (normalized
radio AF or browser gain, `null` when unobserved), `target` (`radio` or
`playback`), `enabled`, and `maxLevel`. Setters use the existing RX audio UI
handlers: browser monitoring changes browser playback gain, local listening
changes the active receiver's radio AF. Offline/powered-off/unsupported or
unobserved level requests and non-finite/out-of-range levels are refused.
Level requests in MUTE are refused; mode changes remain available.
Mode changes retain the UI's mute/unmute and resource-demand behavior;
these booleans do not acknowledge radio completion.

**Added in 3.6.0 (not yet released)** — absent from v3.5.1. The method below
exists on `main` only; an extension must feature-detect it
(`typeof host.getPanoramaSnapshot === 'function'`) and must not assume the
v3 API number implies it.

`getPanoramaSnapshot(options?)` serves a local extension (for example a Pro
panel) that needs a picture of the panorama. It resolves to `{ blob, width, height,
capturedAt, receiver? }`: the spectrum pane above the waterfall at their
on-screen proportions, scaled down to `options.maxWidth` (default 1024, never
upscaled) and encoded as `options.format` (`image/jpeg`, the default, or
`image/png`). `capturedAt` is the ISO 8601 readback time; `receiver` is the
receiver index the panorama shows and is omitted for audio FFT and SDR
sources. The first mounted panorama with a visible pane is captured; a hidden
pane is left out. The picture holds what the panes paint on their canvases —
the spectrum trace with its grid, passband and tune marker. Overlays drawn as
page elements (band plan, DX spots, the waterfall passband shading and status
banners) are not in it. The promise never rejects: no visible panorama,
invalid options, a failed readback or a failed encode resolve to `null` with a
`console.warn` whose first argument is `panorama_snapshot.<reason>`
(`no_panorama`, `invalid_options`, `context_lost`, `capture_failed`,
`encode_failed`); `context_lost` means a WebGL pane lost its context, which
would otherwise read back as a black picture. A failed capture leaves the
live panes running. It is an on-demand picture, not a stream: call it on a
user action or a slow timer, not per animation frame. Calls made while a
capture with the same options is in flight share it and resolve to the same
result object. These
paths are exercised by `frontend/src/lib/canvas/__tests__/panorama-snapshot.test.ts`.

The embedding host can supply report, language and health controls using the exported
`LocalExtensionHostDeclaration` from `local-extensions/host-ui.ts`:

```ts
const controls: LocalExtensionHostDeclaration = {
  version: 1, report: true, language: true, health: true,
};
const meta = document.createElement('meta');
meta.name = 'rigplane-local-supervisor';
meta.content = JSON.stringify(controls);
document.head.append(meta); // before mounting the Core frontend
```

This is a host declaration, separate from the extension manifest. Absent,
malformed, or unsupported declarations default the flags to `false`.
`report: true` hides Core's report button; `language: true` hides the entire
Core language settings section. Optional `health: true` hides the status bar's
radio, control-link, HTTP, bad-link and audio indicators, the control-link-lost
banner, Offline label and Connect/Disconnect button. Only literal `true` enables
health ownership; omitted, false or malformed health values preserve these
controls, including in existing version-1 declarations. Power, skin/layout,
Radio Controls, managed TOT, scope, the TX codec fallback warning and Now Playing
remain available under their existing conditions. Core-only hosts keep all
controls. Declare only controls the embedding host actually supplies.

The default host validates commands through
`frontend/src/lib/runtime/commands/radio-intents.ts: dispatchRadioIntentWithResult`.
Only known non-TX commands with exact parameter shapes are accepted, including
an explicit receiver wherever required. Unknown names, PTT names, extra keys
and missing required parameters return `false` without dispatch.

`LocalExtensionHostApiV2.sendCommand` and `dispatchCommand` return the current
client transport boolean. `true` means the current socket accepted the send;
an offline idempotent command can return `false` while queued with a pending
lifecycle. Thus `false` is not cancellation or proof that no send can occur
later. Neither result establishes radio acknowledgement, server admission or
completion. These paths are exercised by
`frontend/src/lib/local-extensions/__tests__/host-api.isolated.test.ts` and
`frontend/src/lib/local-extensions/__tests__/manifest.test.ts`.
See the [3.0 migration guide](../migrate.md) for examples and the distinct TX
ownership contract. Package, host API and manifest-schema versions are
separate; this Core contract does not certify a Pro release.

**Breakage policy.** Additive changes only between major versions. Bump
`LOCAL_EXTENSION_HOST_API_VERSION` (numeric, in `host-api.ts`) on any
breaking change to a function signature or interface shape. The string
version in `manifest.ts` mirrors this and is bumped together. Pro relies
on this contract — coordinate breaking changes through the rigplane
issue tracker before merging.

See also `docs/architecture/open-core-policy.md` (when published as part
of #1276) for the policy framing.

Example (valid):

```python
from rigplane import create_radio, Radio, LanBackendConfig, MetersCapable
```

### Tier 2 — Best-effort

Available via `from rigplane import …`, but loaded lazily through PEP 562
`__getattr__` so they do not pull their subsystem into memory until the name
is actually accessed. Breaking changes require a **CHANGELOG note plus a
minor version bump**. No semver guarantee — these may be reshaped or moved
without a major version.

- `IcomRadio`, `IcomCommander`, `Priority`
- Transport: `IcomTransport`, `ConnectionState`, `RadioConnectionState`
- Protocol: `parse_header`, `serialize_header`, `identify_packet_type`
- Auth: `AuthResponse`, `StatusResponse`, `encode_credentials`,
  `build_login_packet`, `build_conninfo_packet`, `parse_auth_response`,
  `parse_status_response`
- Commands: individual CI-V helpers (`get_freq`, `set_freq`,
  `get_mode`, `set_mode`, scope get/set, etc.), `build_civ_frame`,
  `parse_civ_frame`, `IC_7610_ADDR`, `CONTROLLER_ADDR`, `RECEIVER_MAIN`,
  `RECEIVER_SUB`
- Scope: `ScopeAssembler`, `ScopeFrame`; scope rendering (`SCOPE_THEMES`,
  `amplitude_to_color`, `render_scope_image`, etc.) when Pillow is
  available
- Hamlib discovery: `build_hamlib_discovery_payload` (canonical:
  `rigplane.backends.discovery`; also via `from rigplane import
  build_hamlib_discovery_payload`; promoted from internal CLI in MOR-911)
  and its `validation` object type `HamlibValidationPayload` (canonical:
  `rigplane.backends.discovery`)
- LAN radio liveness: `probe_lan_radio` (canonical:
  `rigplane.backends.discovery`; also via `from rigplane import
  probe_lan_radio`; unicast "Are You There" for one known host, MOR-3669)
- Audio primitives: `audio.backend.AudioBackend`,
  `audio.backend.PortAudioBackend`, `audio.backend.FakeAudioBackend`
- DSP utilities: `audio.dsp.NoiseGate`, `audio.dsp.RmsNormalizer`,
  `audio.dsp.Limiter`, `audio.dsp.DspPipeline`
- Audio configuration and devices: `audio.config.AudioConfig`,
  `audio.usb_driver.UsbAudioDriver` (and similar audio-stream primitives)
- Audio pipeline types: `AudioPacket`, `AudioState`, `AudioStats`,
  `AudioStream`, `JitterBuffer`, `AUDIO_HEADER_SIZE`
- WebRTC wire contracts for an out-of-process offerer or station agent
  (MOR-272). **Provisional until Pro ships remote access:** names and
  shapes may still change in a minor release without a deprecation cycle;
  they freeze into the normal tier-2 policy once a Pro release uses them.
  The generic data-channel attach frame and its ack
  (`ClientChannelParams.to_attach_frame` / `from_attach_frame`,
  `ChannelAttachedAck.encode` / `from_frame`, `ChannelKind`); compressed
  control texts for a client that asks (`encode_deflated_text` /
  `decode_deflated_text`, `TEXT_DEFLATE_MAX_BYTES`); stamped texts for a
  client that sends them (`encode_sent_mark` / `decode_sent_mark`: the
  client's monotonic ms, 8 bytes big-endian before each `control` text
  with `sent_clock`, or each `rigctl` v2 text; `REQ_HEAD.sent_ms` on
  `api`); the K5
  data-channel set (`DATA_CHANNELS` of `DataChannelSpec`, `DataChannelLabel`:
  `control`, `api`, `scope`, `scope-text`, `audio`, `audio-text`, `rigctl`
  — `rigctl` is ordered, reliable and text-only); the
  answerer's ICE gathering policy (`IceServer`, `IceGatheringPolicy`,
  `GATHER_TIMEOUT_S`, `install_ice_gathering_policy`,
  `apply_ice_gathering_policy`); the answerer HTTP contract of
  `POST /api/v1/transport/webrtc/offer` and `/ice-candidate`
  (`WebRtcOffer`, `WebRtcAnswer`, `WebRtcIceCandidate` with its
  `IceCandidateInit` — `candidate`, `sdpMid`, `sdpMLineIndex`, `None`
  ends the trickle — and `WebRtcRequestError`); and the `webrtc` block of
  `GET /api/v1/capabilities` (`WebRtcTransportStatus`). Canonical modules
  stay in `rigplane.web.*` (tier 3); import these names from `rigplane`.
  The server parses and builds the same wire bodies through these types.
  The [WebRTC CAT offerer](web.md#webrtc-cat-offerer) negotiates a version with
  `WebRtcTransportStatus.select_rigctl_version()`, uses
  `ClientChannelParams.to_attach_frame()` with `rigctl_version` set and the
  server's `from_rigctl_attach_frame()` codec, and waits for admission via
  `decode_rigctl_attach_result()` before sending newline-terminated text.
  The browser wire JSON's `data_channels` list excludes this channel.
  Session-ended observation is opt-in through `WebRtcOffer.correlation_id`:
  at most 128 characters from `[A-Za-z0-9._:-]`, echoed unchanged and never
  interpreted; missing/null means no event. `WebRtcSessionEnded` and `WebRtcPath`
  define the five-field `webrtc_session_ended` event on `/api/v1/ws`'s `events`
  stream. `ended_at` is integer Unix seconds; `ever_connected` is sticky; the
  producer currently uses `path="unknown"`. Delivery is best-effort: an event
  may be dropped when the events queue is full, is never retried, and never
  blocks teardown; there is no replay or reliable-delivery guarantee. The
  `WebRtcSessionEndReason` values are stable public API, overriding the
  provisional naming policy above for these reason strings:
  `peer_failed` (peer failed), `peer_closed` (peer closed),
  `negotiation_failed` (SDP negotiation failed), `close_requested` (single-session
  close requested), `all_sessions_closed` (close-all requested),
  `turn_allocation_lost` (allocation recovery failed), and
  `turn_credentials_expired` (TURN rejected the authenticated nonce retry).
  Receivers retain unknown future reason strings. See [the wire contract](web.md#optional-session-ended-observation)
  and `src/rigplane/web/transport/webrtc_contract.py: WebRtcSessionEnded`.
  Also provisional: TURN selection by transport (`select_turn_url`,
  `UdpReachabilityCache`: a grant's url order carries no meaning, the one
  TURN url aiortc uses is chosen from a cached UDP reachability probe), and
  the `api` channel frame contract (`ApiFrame`, `ApiFrameError`,
  `ApiMessageType`, `ApiRequestHead`, `api_request_messages`,
  `ApiResponseHead`, `ApiErrorFrame`, `ApiPayloadError` and
  `parse_api_server_frame`, the consumer-side parsers of RES_HEAD and ERROR
  payloads that skip unknown fields and unknown frame types,
  `API_SEND_HIGH_WATER_BYTES`: frames of at most 16 KB in both directions,
  at most 32 KB buffered before a sender waits).
- HTTP/WS query contracts (MOR-4252): `CONTROL_WS_QUERY_KEYS`,
  `ControllerRole` and `ControlWsQuery` for the `GET /api/v1/ws` query,
  `MEMORIES_QUERY_KEYS` and `MemoriesQuery` for the
  `GET /api/v1/memories` query. Each contract type carries Core's own
  lenient parse (`accept`) and the strict allowlist/cardinality parse a
  gateway may enforce (`parse`); Core's own handlers consume the same
  definitions (canonical modules `rigplane.web.channel_attach` and
  `rigplane.web.memory_api`). See `docs/api/web.md` § "Query contracts".

Example (valid, lazy-loaded):

```python
from rigplane import IcomRadio, IcomCommander  # tier-2 — works, but no semver guarantee
```

### Tier 3 — Internal

Subject to change without notice. **Not** re-exported from the top-level
package. Importing these from production source outside the owning
subsystem triggers ruff `TID251`. Tests are exempt (see existing
`tests/* per-file-ignores` in `pyproject.toml`).

- `rigplane.web.*` — internal to the web subsystem
- `rigplane.rigctld.*` — internal to the rigctld subsystem
- `rigplane.cli` — internal to the CLI
- `rigplane.radio.IcomRadio` — legacy direct-import path (use tier-2
  re-export from `rigplane` instead)
- Most underscore-prefixed modules (`_connection_state`,
  `_shared_state_runtime`, …)

Example (invalid — flagged by `TID251` outside the owning subsystem):

```python
from rigplane.web.handlers import ControlHandler  # tier-3 — forbidden in production
from rigplane.rigctld.server import RigctldServer  # tier-3 — forbidden in production
```

### Migration policy

- **Promote tier 2 → tier 1.** Cite real-world usage in a PR; the tier-1
  list grows by addition and is reviewed in the open. CHANGELOG entry under
  `### Added`.
- **Demote tier 1 → tier 2.** Requires a major version bump. CHANGELOG
  entry under `### Changed`.
- **Remove a tier-1 symbol.** Requires a major version bump **and** a
  two-minor-release deprecation cycle (`DeprecationWarning` for at least
  two minor releases before removal).
- **Add a new tier-1 symbol.** PR + CHANGELOG entry under `### Added`. The
  symbol must be re-exported from `rigplane/__init__.py` and listed in this
  document.
- **Tier 2 / tier 3 changes.** May happen in any minor release with a
  CHANGELOG note. No deprecation cycle is required, but a one-release
  warning is preferred when a tier-2 symbol is being removed entirely.

---

## Session lifecycle: version and compatibility {#session-lifecycle-version-and-compatibility}

The session lifecycle symbols were introduced in **v2.11** as Tier 1 (semver-
stable, contract-grade) per decision D6 in
`docs/architecture/2026-06-22-radio-session-lifecycle.md`.

### Why these are a hard contract

`RadioSessionLifecycle` and its companion types cross the `rigplane-core` /
`rigplane-pro` **version boundary**.  `rigplane-pro` imports ONLY blessed
`rigplane.*` symbols (enforced by `.importlinter` `public-sdk-only` contract).
Changing any signature or removing any symbol therefore requires a **coordinated
core ↔ Pro cadence** per `rigplane-pro/docs/contracts/COMPATIBILITY.md`
(MOR-885).

### Additive-only rule

Changes to these symbols MUST follow the additive-only policy:

- **Adding a new `LifecycleState` or `LifecycleErrorReason` member** is
  additive.  Consumers MUST handle unknown enum values (e.g. with an
  `else`/`default` branch) to survive future additions.
- **Adding a field to `LifecycleEvent` or `LifecycleStatus`** MUST use
  `field(default=…)` so existing call sites constructing these types do not
  break (prefer factory methods on the concrete implementation for construction;
  consumers should read fields by name).
- **Renaming or removing any symbol, field, or enum member** requires a
  **major version bump** and a two-minor deprecation cycle.
- **Changing a method signature** (parameters, return type) is a breaking
  change and requires a major version bump.

### Lockstep pin (Phase D / E)

When a new core release adds or changes these symbols:

1. Bump `rigplane[bridge]==X` in `rigplane-pro/pyproject.toml` **and**
   `CORE_VERSION` **together** — they must match or `gate-pytest` fails
   (known coupling, `rigplane-pro/memory/release-core-pin-pyproject-coupling.md`).
2. Rebuild the Tauri sidecar fully (not `--skip-sidecar`) so the lifecycle
   ships in the packaged app.

### Import path

Pro MUST import lifecycle symbols via the top-level package::

    from rigplane import RadioSessionLifecycle, LifecycleState, ...

Direct imports from `rigplane.runtime.session_lifecycle` are also supported (the
module is Tier 1), but the `rigplane.*` path is what the `public-sdk-only`
import-linter contract validates.

---

## Summary

- **Use for new code**: `create_radio`, `Radio`, backend configs, capability protocols, exceptions, `RadioState`, profiles, `sync.IcomRadio` for blocking use, and `RadioSessionLifecycle` / `LifecycleState` for lifecycle observation.
- **Use when needed**: Individual commands, transport, auth, and audio/scope types for custom pipelines or debugging.
- **Internal**: Modules and symbols whose names start with `_` (e.g. `_connection_state`, `_shared_state_runtime`) are not part of the public API and may change without notice.

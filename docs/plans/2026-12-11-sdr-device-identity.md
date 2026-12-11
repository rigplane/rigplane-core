# SDR device identity: reuse the descriptors key

Scope: MOR-5509; reuse note for the parked candidate
`77c83bdd6a29cb9496c85aea97cc3556106ec98b`. All file:line references below
refer to that commit, inspected with `git show` and the diff against
`origin/main`. The changes below are proposed, not implemented.

## One identity producer

The user manually chooses a generic SDR from enumeration. Generic SDRs are
never automatically selected. RigIQ automatic detection is outside this scope.

`src/rigplane/sdr/descriptors.py:175`, `choose_device_paths`, already owns the
grouping key: model plus serial at line 188, ambiguity detection at line 197,
and key selection at lines 202–208. A verified `physical_id` takes precedence;
otherwise an unambiguous model/serial pair uses its sole known physical ID or
the pair itself. Unresolved rows use an ordinal fallback. Today the key indexes
`chosen` but is discarded when
`IqDiscoveredSource` is returned at lines 225–237.

Expose that decision as `IqDiscoveredSource.key`; descriptors alone own its
opaque string representation, model/serial, verified aliases, and ambiguity.
Consumers carry it unchanged. Move the Soapy identity-string construction at
`src/rigplane/sdr/soapy_source.py:142` into descriptors, with the provider
supplying observations. An enumeration ordinal is not a persistent device
identity: unresolved ambiguity requires identification/reselection, never
attaching a remembered choice to a new ordinal. No new identity registry.

## Carry the key through existing paths

| Consumer | Today at the parked commit | Required reuse |
| --- | --- | --- |
| **Status** | `src/rigplane/web/server.py:2105`, `_sdr_status_payload`, publishes `_iq_device`'s server-created ID/label once a first-pixels sequence exists (2143–2186). Discovery can supply that record. | Publish `deviceId` from acquisition's descriptors key and label from its descriptor record. Separate remembered selection from active identity; clear the latter on loss/reopen until verified. Discovery and sequences cannot establish identity. |
| **Frames** | `src/rigplane/sdr/scope_source.py:361`, `IqFftSource._emit`, emits `NativeFrame` without device identity. `src/rigplane/scope/hub.py:485`, `_on_frame`, assigns sequences under shared source `iq_fft`. | Carry acquisition's confirmed key as `deviceId` through native frames, hub, wire encoding/decoding, and frontend frames. Preserve it with buffered pixels; never stamp old pixels with current status identity. Keep source category and ordering separate. |
| **Picker** | `src/rigplane/web/server.py:5282`, `_serve_iq_devices`, reuses IDs by spec equality or generates UUIDs. `frontend/src/components-v2/spectrum/ScopeSourceSelector.svelte:18` compares row IDs; `frontend/src/components/spectrum/SpectrumPanel.svelte:171` infers identity from a sequence lower bound. | Set choice `id` to the descriptors key; submit and remember it unchanged. Paint pixels under a device label only when frame `deviceId` equals active status `deviceId`; hold/discard mismatches pending matching status. Include cached frames and both socket arrival orders. |
| **Remote discovery** | `src/rigplane/web/server.py:5274` matches broad selectors to enumerated specs; line 5314 assigns `_iq_device` during listing. `src/rigplane/sdr/soapy_source.py:518` reconnects, opening original arguments at line 558: inventory can name A while acquisition opens B. | Return keyed inventory without changing active identity. Resolve the remembered key to its exact enumerated path before opening; verify opened-device observations through descriptors on every acquisition/reconnect. Only then publish that key in status/frames. Endpoints remain connection data, not hardware keys. |

## Remembered choice and absence

Remember the descriptors key across restart and replug; resolve only that key
on return. Pro already stores Core's `{kind, params}` envelope and validates it
using Core descriptors and parser: retain that flow and associate the key with
the selection, without another Pro identity format or parser.

When the remembered device is absent, retain the choice and show:
**“Selected SDR is unavailable. Reconnect it or choose another device.”**
Do not open another row, first match, or bare remote selector as a fallback.
Ambiguity blocks resumption pending explicit identification/reselection.

## Four P1 findings and deletions

1. **Refused SoapyRemote connection logging — separate small fix.** Reusing the
   key cannot reveal a filtered native log. In
   `src/rigplane/sdr/soapy_source.py:179`, `_discovery_main`, enable native DEBUG
   logging in the isolated probe before SoapySDR loads. Preserve the existing
   refusal reason/warning; verify with native logging or a level-aware fixture.
2. **Unknown wire values hide a live trace — separate small fix.**
   `frontend/src/lib/runtime/scope-stream.ts:277`, `ScopeStream.ingress`, must
   ignore unsupported source/type values before resetting caches or invoking
   the malformed callback that clears `frameSeen`. Verify that both unknown
   values leave the live trace visible.
3. **Picker A / pixels B across sockets — resolved by key propagation and
   equality before rendering.** Verify the label and pixels before delayed
   status arrives, in both arrival orders.
4. **Loopback reconnect misidentifies hardware — resolved by keyed selection,
   inventory-only discovery, and acquisition verification on every reopen.**
   Verify with two devices: removing the selected one must report absence,
   even when the other remains available.

Delete server UUID creation/spec-equality ID reuse, discovery's active-device
assignment and broad-selector identity inference, provider-owned identity
formatting, and `matchesIqDeviceFrame`/`deviceFrameSeq` as identity proof.
Remove `first_pixels_seq` plumbing where it exists solely for that proof;
retain ordinary ordering, health, retry, and TX guards. Replace tests that
accept sequence-based identity with the cases above plus restart, replug,
enumeration reorder, and ambiguity cases. Pro #2666/#2667 wait for this Core
contract; implementation and hardware validation are outside this note.

## Should SDRs have data-driven profiles?

**Partly: yes to a small known-device table feeding the existing descriptors,
with their single identity contract.** Full radio-style profiles would duplicate
the rates, gain ranges, antennas and frequency ranges exposed by the
[SoapySDR device API](https://pothosware.github.io/SoapySDR/doxygen/latest/classSoapySDR_1_1Device.html),
subject to each module's implementation.

Put model/name matching, friendly labels, default sample rate, preference/reason
and declarative quirks (RSPduo tuner modes) in one data file. Exclude capability
ranges, live state, per-unit identities, endpoints and executable device logic;
validate defaults at runtime and preserve explicit user selection.
Offline inspection confirms `src/rigplane/sdr/descriptors.py: IqKnownPath`
supports matching, model, preference/reason and a fallback rate;
`src/rigplane/sdr/runtime.py: discover_iq_sources` has `known_paths=()` but no
production data source. A loader and label/quirk fields remain to be added;
`src/rigplane/sdr/soapy_source.py: _inspect_soapy` currently hardcodes RSPduo
handling. Core does not yet query all the runtime capabilities above.
`rigs/examples/sdrplay_rspdx.toml` proposes a native-API radio backend;
repository reference search found no runtime consumer.

With that plumbing, an SDR supported by a compatible Soapy module should need
only a row. The substantial cost is packaging modules/dependencies, ABI/licence
checks per platform and discovery/stream/reconnect validation; missing driver
support still needs code. Keep Core MIT; Pro owns packaging, and a module's
permissive licence does not clear its dependencies for distribution.

Upstream checks online found the following; these are not bundle clearance:

| Device | Soapy module | Native dependency |
| --- | --- | --- |
| SDRplay | [SoapySDRPlay3: MIT](https://github.com/pothosware/SoapySDRPlay3#licensing-information) | Proprietary SDRplay API; MOR-5509 requires user installation, never bundling. EULA/redistribution terms not verified here. |
| RTL-SDR | [SoapyRTLSDR: MIT](https://github.com/pothosware/SoapyRTLSDR#licensing-information) | [librtlsdr: GPL-2.0-or-later](https://github.com/osmocom/rtl-sdr/blob/master/src/librtlsdr.c); requires a distribution decision beyond the module's MIT label. |
| Airspy | [SoapyAirspy: MIT](https://github.com/pothosware/SoapyAirspy) | [libairspy: BSD-3-Clause](https://github.com/airspy/airspyone_host/blob/master/libairspy/src/airspy.c). |
| HackRF | [SoapyHackRF: MIT](https://github.com/pothosware/SoapyHackRF) | [libhackrf: BSD-3-Clause](https://github.com/greatscottgadgets/hackrf/blob/main/host/libhackrf/src/hackrf.c); this does not classify other HackRF components. |

Offline, this checkout established the integration hooks and example status,
but supplied no vendored module licence texts or platform bundles to audit;
exact shipped versions, transitive dependencies and redistribution compliance
remain unverified.

## What ships today, and the RTL-SDR ruling

Checked 2026-12-11 against the build records of the 0.10.0-beta.32 candidate desktop installers
(macOS, Windows x64/arm64, Linux x64/arm64): they contain no Soapy module and no native SDR
library (no SoapySDR, librtlsdr, libairspy, libhackrf or SDRplay API).

Ruling for now: librtlsdr (GPL-2.0-or-later) is not bundled. RTL-SDR support, when it comes, uses a
user-installed driver, as SDRplay does. Revisit only when RTL-SDR work is actually planned.

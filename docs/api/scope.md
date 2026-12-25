---
robots: noindex, follow
---

# Scope / Waterfall

Spectrum and waterfall data from the radio's scope display.

## WebSocket subscriptions

`/api/v1/scope` multiplexes radio, audio FFT and IQ FFT subscriptions on one
physical WebSocket. Each subscription is keyed by `sourceId` and `receiver`;
a subscribe with the same key replaces only that subscription, while distinct
keys coexist. The former `/api/v1/audio-scope` endpoint is removed. Opening a socket does not
start a source: send a subscription first. Source IDs are `radio`, `audio_fft`
and `iq_fft` when the corresponding producer is available.

Audio FFT requires observed frequency, filter width and mode. The web adapter
maps `USB`, `LSB`, `AM`, `FM`, `WFM` and the data/narrow aliases declared in
`src/rigplane/web/scope_sources.py: _AUDIO_MODE_ALIASES`. Explicit `CW-U` and
`CW-L` additionally require observed CW pitch. The ambiguous `CW`, `CW-R`,
`RTTY`, `RTTY-R` and `DV` modes keep main's symmetric VFO-centered placement:
the mode filter rule bandwidth, or the full spectrum when the profile declares
no rule. See
`src/rigplane/web/scope_sources.py: WebScopePcmTap.facts`.

```json
{"type":"subscribe","sourceId":"radio","receiver":0,"view":{"follow":"vfo","spanHz":100000},"width":1024,"maxFps":10}
```

An absolute view uses `{"startHz":14100000,"endHz":14200000}` instead of
`follow` and `spanHz`. Audio and IQ sources use `receiver: null`. The reply is
`type: "granted"` with `sourceId`, `receiver`, `view`, `coverage`, `width` and
`fps`. `coverage` can be null. A source with `resolution: "view"` grants the
requested width. A source with `resolution: "fixed"` caps it at the native
bin count when known. For radio sources, `RadioScopeSource.feed_frame` in
`src/rigplane/runtime/radio_scope_source.py` observes native width from the
assembled pixel payload separately for each receiver; null and out-of-range
frames retain that receiver's prior width. Audio FFT native width is the emitted
passband crop's bin count, not the full FFT size; see
`src/rigplane/audio/scope_source.py: AudioFftSource._emit`.
If a fixed source's native width is unknown for the requested receiver, the
initial grant provisionally echoes the requested width.
When the observed width changes, the server sends an updated `granted` before
the corresponding binary frame; existing subscriptions need no new request.

### View rendering

A plugin can implement `ViewRenderingSource` in
`src/rigplane/scope/models.py`. The hub sends it the distinct pairs of requested
view and granted width from subscriptions with positive FPS. A
`RenderedFrame` supplies the absolute view, coverage and bins for its
`RenderRequest`. The hub sends those bins directly to matching subscriptions
using their existing frame-rate limits. Until a matching render arrives, the
hub projects the source's canonical line. Once a render arrives, that
subscription uses renders for its current request. A failed render-demand
update or a source restart restores canonical fallback. Native consumers
always receive the canonical line.

### Request sequence and request state

A subscription may carry an optional `requestSeq` (a non-negative integer).
It is the client's own number for that request, scoped to its connection: the
server only echoes and orders it and never interprets it. A grant for such a
subscription carries `requestSeq` and `requestState` (`"pending"` or
`"settled"`, a string enum that may grow). `requestSeq` in a grant is the
highest request that grant accounts for; the server may fold fast requests,
so a grant saying 6 leaves a later request 7 pending on the client. A grant
echoes the `requestSeq` of the subscription it answers, so the numbers in
grants can go down: a client may send `requestSeq` 0 after higher numbers on
the same connection (a passive surface that makes no request of its own), and
that grant says 0, settled, and nothing about the earlier requests. See the
`seq0-after-seq3` case in `tests/fixtures/scope-control/replies.json`.

Only a new request writes. The server applies a subscription's follow width
(a span write) only when its `requestSeq` is greater than the last one it
applied on that connection. A re-sent subscription with the same `requestSeq`
(a resize, a visibility or frame-rate change) carries the follow width as
context and writes nothing; its grant follows the radio's own window. A fresh
connection (page load or reconnect) starts at `requestSeq` 0, and 0 is never a
request: by itself it causes no span write and its grant is settled, with one
exception. When Core restored the radio's own span because the last web viewer
had left, the radio source remembers the span it replaced, and the first
context-only web follow subscription for that receiver consumes that memory: if
its width maps to the remembered preset, the scope mode takes a span and a live
read still shows the restored span, the remembered span is written once —
unless the session is transmitting or a radio report meanwhile moved the
applied span, in which case the memory is consumed and nothing is written. See
`src/rigplane/runtime/scope_session.py: ScopeSession.resume_span`. Without `requestSeq` a subscription behaves as before. The hub itself
does not skip a re-sent subscription whose view is unchanged; only the scope
session's same-preset skip avoids a repeated span SET, which does not cover a
width the radio changed meanwhile. See
`src/rigplane/web/handlers/scope.py: ScopeHandler._handle_control`.

"Settled" comes only from the grant. A client must not derive it from scope
control state (`scopeControls.span`, field status) or from frame widths. A
request that is still pending when its first grant is sent settles later by a
re-sent `granted` with the same `requestSeq`, before the corresponding binary
frame; there is no other message for it. For a radio source the request
settles as follows:

| What happened to the span write | Settles |
| --- | --- |
| No write needed (same preset, or a FIX/SCROLL-F follow gesture) | in its first grant |
| Refused by the radio | in its first grant; the width is what the radio reports |
| Acknowledged | on the first frame after the acknowledgement |
| Ended with no answer | on the first frame after the write's answer window closed |
| Deferred during transmit or before readiness | stays pending until written, then as above |
| Superseded by a newer request on the same subscription | by the newer request's grant |
| A paused request (`maxFps: 0`): no view action, no frames | in its first grant |

Once a grant says `"settled"` for a `requestSeq`, no later grant for the same
subscription key (`sourceId`, `receiver`) says `"pending"` for that
`requestSeq` or an older one. Settling is tracked per key: a request on another
key of the same socket settles nothing here.
Audio and IQ sources are settled in the first grant. Without `requestSeq`, the
grant has neither field and behaves as before. See
`src/rigplane/runtime/scope_session.py: ScopeSession.span_settled` and
`tests/fixtures/scope-control/control.json`.

### Setting the span from an API client

`set_scope_span` over the control WebSocket or `POST /api/v1/commands` is
refused with `unsupported_command` by design: since the ScopeHub work the span
is a per-client subscription view, so the supported way to change it is a
radio follow subscription (`{"follow":"vfo","spanHz":<full width in Hz>}`,
see above). The direct SDK call `Radio.set_scope_span` is unchanged.
`scopeControls.span` in `GET /api/v1/state` is the radio-wide side of the
same setting: the last span preset index the radio acknowledged, published
within one update of the acknowledgement (MOR-4713) — not a per-client
value. Concurrent clients share the one radio span; the last acknowledged
write wins and the served index follows it.
Send another subscription with the same key to change its view, width or rate;
`maxFps: 0` pauses that subscription. To release one stream, send
`{"type":"unsubscribe","sourceId":"radio","receiver":0}`. Bare
`{"type":"unsubscribe"}` and socket close release all subscriptions. A rejected
update preserves the previous subscriptions; errors include `sourceId` and
`receiver` when a valid target can be parsed. The hub starts the producer when
the first positive-rate subscription arrives and stops it when none remain,
including when all retained subscriptions have `maxFps: 0`. An initially paused
subscription does not start the producer. See
`src/rigplane/scope/hub.py: ScopeHub.subscribe` and `ScopeHub._unsubscribe`.

Frames use the typed v2 schema in
`src/rigplane/scope/models.py: ScopeWireFrame`, encoded by
`src/rigplane/web/protocol.py: encode_scope_frame_v2`. Pixels span the granted
view; coverage describes the supplied subrange. Consumers must mark uncovered
columns rather than stretch the covered data. Null pixels and `outOfRange`
are valid frame states. The hub uses max-hold resampling and latest-wins rate
limiting, so sequence gaps can be intentional.

### Binary wire v2

All multibyte fields are little-endian. The fixed header is 56 bytes, followed
by the source ID, optional blocks and optional pixels. The encoder and decoder are
`src/rigplane/web/protocol.py: encode_scope_frame_v2` and
`src/rigplane/web/protocol.py: decode_scope_frame_v2`; portable examples and
the standalone decoder are in `tests/fixtures/scope-wire/`.

| Offset | Bytes | Field |
| --- | --- | --- |
| 0 | 1 | Message type `0x02` |
| 1 | 1 | Source: radio `0`, audio FFT `1`, IQ FFT `2` |
| 2 | 1 | Flags: bit 0 out of range, bit 1 pixels present, bit 2 device ID, bit 3 extensions |
| 3 | 1 | Source ID length `L`, 1–255 |
| 4 | 2 | Receiver uint16; `65535` means null |
| 6 | 2 | Width uint16, 1–65535 |
| 8 | 4 | Epoch uint32 |
| 12 | 4 | Sequence uint32, wrapping modulo 2³² |
| 16 | 8 | Sent time int64 milliseconds; `-1` means null |
| 24 | 8 | View start float64 Hz |
| 32 | 8 | View end float64 Hz |
| 40 | 8 | Coverage start float64 Hz |
| 48 | 8 | Coverage end float64 Hz |
| 56 | `L` | Printable ASCII source ID without spaces |
| `56+L` | variable | Optional device ID and extension blocks, then pixels |

The device ID block, when present, is a byte length and ASCII identity. Current
hub deliveries omit it. The extension block, when present, is a uint16 byte
length followed by TLVs: a byte type, a byte value length, then that many value
bytes. Type 1 (0x01) has length 9 and carries `level_max` (uint8), `db_floor`
(float32), and `db_per_step` (float32). Type 2 (0x02) has length 9 and is sent
by the audio FFT source only: it carries the frame's own audio axis as they
were when the bins were made — `lower` (uint8, 1 when the axis runs towards
lower RF) and `carrier_hz` (float64), the RF frequency of audio 0 Hz. The client
places the bins with the axis of the frame they arrived with, so a frame
produced before a retune and delivered after the control update keeps its
tones where they were; a frame without the TLV states no axis. Skip unknown
TLVs by length; drop a
frame with unknown flags without clearing the last displayed trace. Equal
coverage edges represent no covered range.

Clients send an optional `features` array on subscribe containing only features
advertised in the server capabilities' `scopeFeatures` array. The server sends
the extension only when `ext` was requested and the source supplies a complete
scale; unknown features and JSON keys are ignored. Legacy peers omit both fields.
`scopeSourceCaps`, when advertised, maps source IDs to `resolution`,
`spanChoicesHz`, `minSpanHz`, `maxSpanHz` and `maxFps`. An absent resolution
means `fixed`. Span limits are expressed in Hz and are null when unspecified.
The subscription FPS remains capped by `maxFps`.

The headless simulator benchmark is
`uv run python qa/bench/dogfood/scope_fps.py --radio simulator --transport sim --both`.
It requests concurrent 1024-pixel/10-fps and 2800-pixel/20-fps streams; each
grant is capped at the source native width. A normal
in-range run passes only when usable pixel delivery reaches at least 80% of
each granted frame rate; native sequence gaps caused by rate limiting are
allowed. Null and out-of-range states are counted separately and do not count
towards usable pixel delivery. See `qa/bench/dogfood/scope_fps.py: collect`.

## Numeric scope summary

**Added in 3.6.0 (not yet released)** — absent from v3.5.1. Everything in
this section (the endpoint, its query parameters, the response schema and
the error contract below) describes `main` only.

`GET /api/v1/scope/summary` samples the configured scope source at its native
view and resolution. It uses the same application access rules as other API
reads. It starts the source when needed and releases its demand when done.

| Optional query parameter | Meaning |
| --- | --- |
| `receiver` | Integer receiver index. Omit to use the source's default. |
| `frames` | Number of fresh frames to average, 1–10, default 3. |
| `timeout_ms` | Sampling deadline in milliseconds, 200–5000, default 2000. |
| `fresh_after` | Ignore frames through this `marker` from an earlier response for the same source, receiver and running server. |

The response includes `source_id`, `receiver` (null for FFT sources without
a receiver selector), `start_hz`, `end_hz`, `center_hz`, `span_hz` and `mode`
(`center`, `fixed`, `scroll-c`, `scroll-f` or `free`). `frames` is the
number used, `age_ms` is the age of the newest frame, and `marker` is its
receipt sequence. After a retune, check the returned frequency range to
confirm the requested band. A geometry change restarts the averaging window.
At the deadline, the response can contain fewer frames than requested.

`level_unit` is `"relative"`. `noise_floor` is the 20th percentile of the
per-bin mean in source units. For FFT sources, each frame's adaptive dB
offset and scale convert its bins to dB before averaging. Peak levels are
relative to the floor of the averaged bins. For Icom hardware,
`ICOM_SCOPE_DB_PER_STEP_ESTIMATE` uses 1.5 dB per step, based on the frontend
display adjustment (`spectrum-renderer.ts: spectrumDisplayAmplitude`).
The fixed scale preserves relative-level rankings across bands on the
same radio. Absolute dB values are approximate.
`signals_over_6db` and `signals_over_12db` count contiguous runs at or above
each threshold. `peaks` lists up to eight strongest 6 dB runs in descending
order, each with `freq_hz` at the maximum bin's centre,
`level_db_over_floor` rounded to one decimal, and `width_hz` across the run.
The response contains no raw bins. An `out_of_range` frame returns a null
floor, zero frames used, zero signal counts, and an empty peak list.

Errors use the usual JSON shape. Invalid parameters return 400, an
unavailable scope returns 404 `scope_unavailable`, and a deadline without
a fresh frame returns 504 `scope_timeout`.

## Overview

Icom radios with spectrum scope (IC-7610, IC-7300, IC-705, etc.) stream real-time spectrum data over the CI-V protocol as unsolicited `0x27 0x00` packets. The `rigplane` library reassembles these multi-sequence bursts and delivers complete frames via callback.

## Quick Start

```python
from rigplane import create_radio, LanBackendConfig
from rigplane.scope import ScopeFrame

async def main():
    config = LanBackendConfig(host="192.168.1.100", username="u", password="p", model="IC-7610")
    async with create_radio(config) as radio:
        frames = []

        def on_frame(frame: ScopeFrame):
            frames.append(frame)
            print(f"{frame.start_freq_hz/1e6:.3f}–{frame.end_freq_hz/1e6:.3f} MHz "
                  f"({len(frame.pixels)} px)")

        radio.on_scope_data(on_frame)
        await radio.enable_scope()

        # ... frames will arrive via callback ...

        await radio.disable_scope()
        radio.on_scope_data(None)  # unregister
```

## Classes

### `ScopeFrame`

```python
from rigplane.scope import ScopeFrame
```

A complete spectrum scope frame, assembled from a burst of CI-V sequences.

| Attribute | Type | Description |
|-----------|------|-------------|
| `receiver` | `int` | 0=MAIN, 1=SUB |
| `mode` | `int` | 0=center, 1=fixed, 2=scroll-C, 3=scroll-F |
| `start_freq_hz` | `int` | Lower edge frequency in Hz |
| `end_freq_hz` | `int` | Upper edge frequency in Hz |
| `pixels` | `bytes` | Amplitude values as the radio sent them: raw bytes joined without scaling or clamping. Full scale is profile-dependent (`[spectrum] amp_max` — 200 on the IC-7610, 160 on the other Icom profiles that declare it), so do not assume 0–160 |
| `out_of_range` | `bool` | True if scope data is out of range |

**IC-7610 parameters:**
- Up to 689 pixels per frame
- 15 sequences per burst (SpectrumSeqMax=15)
- Amplitude full scale 200 (`SpectrumAmpMax`); the frame carries the raw bytes unscaled
- Dual receiver support (main + sub independently)

### `ScopeAssembler`

```python
from rigplane.scope import ScopeAssembler
```

Low-level assembler that reconstructs `ScopeFrame` objects from raw CI-V `0x27 0x00` payloads. Maintains independent state for main and sub receivers.

```python
asm = ScopeAssembler()
frame = asm.feed(raw_payload, receiver=0)  # payload after receiver byte
if frame is not None:
    process(frame)
```

Most users should use `radio.on_scope_data()` (on the `Radio` returned by `create_radio`) instead of `ScopeAssembler` directly.

## Scope Command Builders

Low-level CI-V command builders for scope control. All take a required `to_addr`, an optional `from_addr`, and a required keyword-only `cmd_map` (see [Commands](commands.md) for the contract).

| Function | CI-V | Description |
|----------|------|-------------|
| `scope_on()` | `0x27 0x10 0x01` | Enable scope display |
| `scope_off()` | `0x27 0x10 0x00` | Disable scope display |
| `scope_data_output(on)` | `0x27 0x11` | Enable/disable wave data output |
| `scope_main_sub(receiver)` | `0x27 0x12` | Select scope receiver (0=MAIN, 1=SUB) |
| `scope_single_dual(dual)` | `0x27 0x13` | Single/dual scope mode |
| `scope_set_mode(mode)` | `0x27 0x14` | Set scope mode (0–3) |
| `scope_set_span(...)` | `0x27 0x15` | Set scope span by index into the radio's declared span table — full signature below |
| `scope_set_edge(edge)` | `0x27 0x16` | Set scope edge (1–4) |
| `scope_set_hold(on)` | `0x27 0x17` | Scope hold on/off |
| `scope_set_ref(ref)` | `0x27 0x19` | Set reference level in dB (-30.0 to +10.0) |
| `scope_set_speed(speed)` | `0x27 0x1A` | Set speed (0=fast, 1=mid, 2=slow) |
| `scope_set_vbw(narrow)` | `0x27 0x1D` | Video bandwidth (narrow/wide) |
| `scope_set_rbw(rbw)` | `0x27 0x1F` | Resolution bandwidth (0=wide, 1=mid, 2=narrow) |

`scope_set_span` is the one builder with more than the common arguments;
this is its real signature (3.5.1):

```python
scope_set_span(
    span: int,
    to_addr: int,
    from_addr: int = CONTROLLER_ADDR,
    *,
    cmd_map: CommandMap,
    presets: tuple[int, ...],
    receiver: int | None = None,
    value_bytes: int = 5,
) -> bytes
```

`cmd_map` and `presets` are required keyword-only arguments with no
default; `from_addr`, `receiver`, and `value_bytes` have defaults. Pass `RadioProfile.scope_span_presets_hz`
as `presets` and `RadioProfile.scope_span_value_bytes` as `value_bytes`. The
`value_bytes` default of five is the Icom BCD field; the Xiegu G7250 profile
declares six.

## Protocol Details

The radio sends spectrum data as a burst of CI-V frames:

```
FE FE <to> <from> 27 00 <receiver> <seq_bcd> <seq_max_bcd> <data...> FD
```

- **Sequence 1**: Metadata — mode, start/end frequency (5-byte BCD each), out-of-range flag
- **Sequences 2..N-1**: Pixel amplitude data (50 pixels per sequence)
- **Sequence N**: Final pixel chunk, frame complete

In center mode, the radio sends center frequency and half-span; the assembler expands these to actual edge frequencies.

Scope data arrives **unsolicited** mixed with normal CI-V traffic. The library processes it as a side-effect in the CI-V receive loop without blocking command responses.

## Capture Helpers

### `capture_scope_frame()`

```python
async def capture_scope_frame(self, timeout: float = 5.0) -> ScopeFrame
```

Enable scope and capture one complete frame. Does NOT disable scope after.

### `capture_scope_frames()`

```python
async def capture_scope_frames(self, count: int = 50, timeout: float = 10.0) -> list[ScopeFrame]
```

Enable scope and capture `count` complete frames. Returns list oldest-first.

**Raises:** `TimeoutError` if fewer than `count` frames arrive within timeout.

## Rendering (optional, requires Pillow)

```bash
pip install rigplane[scope]
```

### `render_spectrum()`

```python
from rigplane.scope_render import render_spectrum

img = render_spectrum(frame, width=800, height=200, theme="classic")
img.save("spectrum.png")
```

Renders a single ScopeFrame as a spectrum plot (amplitude vs frequency) with grid lines and frequency labels.

### `render_waterfall()`

```python
from rigplane.scope_render import render_waterfall

img = render_waterfall(frames, width=800, height=400, theme="classic")
```

Renders multiple frames as a waterfall display. Newest frame at top, color encodes amplitude.

### `render_scope_image()`

```python
from rigplane.scope_render import render_scope_image

img = render_scope_image(frames, output="scope.png", theme="classic")
```

Combined image: spectrum on top, waterfall below.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `frames` | `list[ScopeFrame]` | *required* | Frames (oldest first) |
| `width` | `int` | `800` | Image width |
| `spectrum_height` | `int` | `200` | Spectrum section height |
| `waterfall_height` | `int` | `400` | Waterfall section height |
| `theme` | `str` | `"classic"` | `"classic"` or `"grayscale"` |
| `output` | `str \| Path \| None` | `None` | Save path (PNG) |

### Color Themes

**`classic`** — WSJT-X inspired: dark blue (noise) → blue → cyan → yellow → red (max)

**`grayscale`** — black (noise) → white (max)

Custom themes are `_ThemeSpec` mappings (`background`, `spectrum_line`, `grid`, `label_color` RGB tuples plus a 161-entry `colormap` list, built from anchor points with linear interpolation) added to the `scope_render.THEMES` dict.

## SDK lifecycle

`src/rigplane/runtime/_scope_runtime.py: ScopeRuntimeMixin.enable_scope` and the
web radio source share `src/rigplane/runtime/scope_session.py: ScopeSession`.
Scope writes now await a CI-V acknowledgement for every completion policy:
`fast` and `strict` do not wait for frames; `verify` additionally waits for
scope activity. This changes the former fire-and-forget timing of `fast`.
`disable_scope` releases SDK demand; the last SDK or web release restores the
settings the display changed. A mode, span, edge or fixed-edge slot applied
through `set_scope_mode`, `set_scope_span`, `set_scope_edge` or
`set_scope_fixed_edge` stays on the radio. The wire lifecycle is covered by
`tests/runtime/test_scope_session_wire.py: test_last_release_restores_wire_snapshot_once`
and `test_user_scope_settings_survive_the_last_release`.

Implicit FIXED range selection in
`src/rigplane/commands/scope.py: scope_set_fixed_edge` requires profile `ranges`;
callers can instead provide an explicit `range_index`. Negotiated FIXED views
use only the profiles that declare ranges and their frequency step. The shipped
IC-7610 data cites its CI-V reference in `rigs/ic7610.toml`; profiles without
that data negotiate CENTER views.

Hardware scope providers used by the web server must expose
`src/rigplane/runtime/scope_session.py: ScopeSessionProvider.scope_session`;
this replaces the web-owned writer adapter. Providers must feed frame arrival,
readiness, connection changes and TX observations into that session even when
web subscriptions are paused; Core does this from its RX and lifecycle paths.

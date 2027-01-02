---
robots: noindex, follow
---

# Web Server API

Built-in HTTP + WebSocket interface used by the browser UI and automation clients.

## Stability Contract

The managed-supervisor contract is versioned separately from the browser UI.
The current contract version is `1`.

Stable routes are source-compatible within the same major `/api/v1` namespace:

- existing required response fields remain present;
- new optional fields may be added without a version bump;
- new enum/string values may be added when clients can ignore unknown values;
- removing fields, changing field type, or changing route semantics requires a
  new versioned route or an explicit migration note.

Stable contract metadata is maintained in `rigplane.web.api_contract` and
covered by tests. Pro and other supervisors should depend on the stable routes
below, not on browser static assets, private handler classes, or routes marked
diagnostic/experimental.

## Application authentication removal

Core HTTP and WebSocket clients that can reach the listener need no application
credential. Bearer headers and query tokens no longer authenticate requests.
This changes the previous token-protected route semantics without changing the
`/api/v1` route names. See `src/rigplane/web/web_routing.py: dispatch_http_request`
and `src/rigplane/web/server.py: WebServer._handle_websocket`.

Remove `--auth-token` and `--auth-token-file` from `web` and `station` launch
arguments: they now fail during argument parsing, before radio startup, without
reading a token file. `RIGPLANE_AUTH_TOKEN` is ignored. Programmatic callers must
omit `WebConfig.auth_token` or leave it empty; a nonempty value raises
`ValueError`. See `src/rigplane/cli/__init__.py: _reject_retired_auth_option`,
`_cmd_web`, and `src/rigplane/web/server.py: WebConfig.__post_init__`.

Radio login credentials, bind selection and TLS options retain their existing
roles. Diagnostic send/save/delete requests still use preview-bound
`X-Diagnostic-CSRF`; diagnostic submission still requires consent. The
diagnostic routes no longer carry their own Origin check: the
state-changing-request Origin rule below covers them, and the old
per-handler `check_origin_or_loopback` with its loopback skip is gone. See
`src/rigplane/web/web_routing.py: dispatch_http_request` and
`src/rigplane/web/handlers/diagnostics.py: DiagnosticsHandler`.

### Host allowlist, Origin guards

Without an application credential, the listener itself is the boundary, so
every HTTP route and every WebSocket upgrade now runs a Host allowlist before
any handler. The RAW `Host` request header is checked — never a value derived
from the bind address or a server name. After lowercasing, stripping trailing
dots and the port (bracketed IPv6 such as `[::1]:8470` is handled; a port tail
must be 1-5 ASCII digits), the host part is admitted when it is:

- an IP literal, IPv4 or IPv6;
- a single-label name matching `[a-z0-9]([a-z0-9-]*[a-z0-9])?`;
- a name ending in `.localhost`, `.local`, `.home.arpa` or `.internal`,
  compared case-insensitively;
- a dotted name passed via the repeatable `--allowed-host NAME` flag on the
  `web` command (`WebConfig.allowed_hosts`); a single-label name is decided by
  the pattern above alone.

A MISSING `Host` header is admitted. Everything else — including empty or
malformed values — gets `421` with the JSON body
`{"error": "misdirected request: host not allowed"}`. A refused WebSocket
upgrade gets its `421` before the `101` handshake. See
`src/rigplane/core/host_guard.py: host_header_allowed`,
`src/rigplane/web/web_routing.py: dispatch_http_request` and
`src/rigplane/web/server.py: WebServer._handle_websocket`; refusals log one
throttled WARNING naming the path, Origin and Host
(`src/rigplane/web/server.py: WebServer._log_refused_request`). Pinned by
`tests/test_web_origin_host_guard.py: test_ws_foreign_or_malformed_host_refused_with_421`,
`test_ws_local_hosts_accepted`, `test_http_foreign_or_malformed_host_refused_with_421`,
`test_http_local_hosts_accepted` and `test_ws_allowed_host_flag_admits_configured_name`.

The four WebSocket upgrades (`/api/v1/ws`, `/api/v1/scope`,
`/api/v1/audio` and `/api/v1/rigctl`) and every state-changing HTTP
request — `POST`, `PUT`, `PATCH` or `DELETE` on any path, plus `GET
/clearcache`, which wipes the browser's storage for this origin via its
`Clear-Site-Data` response — enforce the same same-origin `Origin` rule
with no loopback exception: a missing `Origin` is admitted (non-browser
clients; the Pro supervisor's proxy sends none on either leg), while a
present one must be same-origin with the request — scheme, host and
port — and its host must pass the Host allowlist, or else be an origin
the operator configured with the repeatable `--trusted-origin` flag on
`web` (`WebConfig.trusted_origins`), in which case the request's own
`Host` header must still pass the Host allowlist. Anything else is
refused with `403` and the JSON body
`{"error": "forbidden: origin not allowed"}` before any handler or
upgrade runs. Read-only `GET`/`HEAD` routes admit any `Origin`. The one
comparison lives in `src/rigplane/core/host_guard.py: origin_matches_host`
behind `src/rigplane/core/host_guard.py: same_origin_allowed`, applied by
`src/rigplane/web/web_routing.py: dispatch_http_request` (HTTP requests)
and `src/rigplane/web/server.py: WebServer._handle_websocket`
(upgrades). Pinned by `tests/test_web_origin_host_guard.py:
test_ws_foreign_origin_refused_before_upgrade`,
`test_ws_same_origin_accepted`, `test_ws_missing_origin_accepted`,
`test_http_state_changing_foreign_origin_refused`,
`test_http_state_changing_same_origin_admitted`,
`test_http_state_changing_missing_origin_admitted`,
`test_http_origin_checked_before_route_semantics`,
`test_http_clearcache_foreign_origin_refused`,
`test_http_clearcache_missing_origin_admitted` and
`test_http_read_only_get_foreign_origin_still_admitted`, plus
`tests/test_web_diagnostics.py: test_cross_origin_send_blocked`,
`test_loopback_bind_foreign_origin_refused` and
`test_loopback_bind_no_origin_admitted`.

The `authRequired` runtime and station fields remain Boolean and are now `false`
(`src/rigplane/web/server.py: WebServer._serve_runtime`,
`WebServer._station_readiness_payload`).

## HTTP Endpoints

### Stable Supervisor Endpoints

These routes are part of the Pro/supervisor compatibility surface:

| Method | Path | Purpose |
|-------|------|---------|
| `GET` | `/healthz` | Process/API liveness |
| `GET` | `/readyz` | Station readiness, returns `503` until radio is ready |
| `GET` | `/api/v1/runtime` | Process, bind, radio, rigctld, bridge, and diagnostic runtime status |
| `GET` | `/api/v1/station` | Friendly station-server identity, readiness, and next-action status |
| `GET` | `/api/v1/info` | Runtime model/capability summary |
| `GET` | `/api/v1/state` | Canonical current state snapshot |
| `GET` | `/api/v1/capabilities` | Full profile-backed capabilities |
| `GET` | `/api/v1/audio/analysis` | Audio analysis snapshot when analyzer is active |
| `GET` | `/api/v1/audio/candidates` | On-demand USB audio device candidates for the configured radio (`404` without a USB audio driver; `source` names the topology or name-fallback path) |
| `GET` | `/api/v1/managed-transmit` | Managed transmit authority snapshot |
| `POST` | `/api/v1/managed-transmit/command` | Submit a latched transmit or force-off intent |
| `PUT` | `/api/v1/managed-transmit/tot` | Update the managed transmit time-out |
| `GET` | `/api/v1/bridge` | Audio bridge status |
| `POST` | `/api/v1/bridge` | Start audio bridge |
| `DELETE` | `/api/v1/bridge` | Stop audio bridge |
| `POST` | `/api/v1/commands` | Apply one structured radio command and answer with its outcome |
| `POST` | `/api/v1/commands/batch` | Apply a stateless ordered command batch |

### Other Web UI Endpoints

| Method | Path | Purpose |
|-------|------|---------|
| `GET` | `/api/v1/dx/spots` | Buffered DX spots |
| `GET` | `/api/v1/band-plan/config` | Active band-plan region |
| `GET` | `/api/v1/band-plan/layers` | Band-plan layers metadata |
| `GET` | `/api/v1/band-plan/segments?start=<hz>&end=<hz>&layers=<csv>` | Band-plan overlay segments; `plansLoaded` is false when this install has no band-plan data (an empty list is then not authoritative) |
| `GET` | `/api/v1/eibi/status` | EiBi loader status |
| `GET` | `/api/v1/eibi/stations` | EiBi station list (paged/filterable) |
| `GET` | `/api/v1/eibi/segments?start=<hz>&end=<hz>&on_air=true` | EiBi overlay segments |
| `GET` | `/api/v1/eibi/identify?freq=<hz>&tolerance=<hz>` | Broadcast stations scheduled now within `tolerance` of `freq` (default 2000 Hz); `on_air_for_s` is the time until an entry leaves the schedule |
| `GET` | `/api/v1/eibi/bands` | EiBi frequency bands |
| `POST` | `/api/v1/transport/webrtc/offer` | Gated WebRTC DataChannel SDP exchange |
| `POST` | `/api/v1/transport/webrtc/ice-candidate` | Gated WebRTC ICE trickle for a negotiated session |

### Control Endpoints

| Method | Path | Purpose |
|-------|------|---------|
| `POST` | `/api/v1/radio/connect` | Connect/reconnect radio control path |
| `POST` | `/api/v1/radio/disconnect` | Disconnect radio control path |
| `POST` | `/api/v1/radio/power` | Power on/off (body `{"state": "on"}` or `{"state": "off"}`) through the backend's `set_powerstat` |
| `POST` | `/api/v1/commands` | Apply one structured radio command and answer with its outcome |
| `POST` | `/api/v1/commands/batch` | Apply a stateless ordered command batch |
| `POST` | `/api/v1/civ/transaction` | Send one scoped raw CI-V transaction |
| `POST` | `/api/v1/band-plan/config` | Change active region and reload band plans. The plans ship in the wheel (`rigplane/band-plans`); the chosen region is written to `_config.toml` inside that directory, so the installation must be writable (a source checkout or a user-owned virtualenv) for the choice to persist |
| `POST` | `/api/v1/eibi/fetch` | Fetch/refresh EiBi dataset |

### WebSocket Routes

Stable supervisor routes:

| Path | Purpose | Availability |
|------|---------|--------------|
| `/api/v1/ws` | Control events and commands | always |
| `/api/v1/scope` | Explicit radio, audio FFT or IQ FFT subscription | when the requested source is available |
| `/api/v1/audio` | Audio control and media frames | when radio/audio backend supports audio |

### Query contracts (MOR-4252)

The query strings of `GET /api/v1/ws` and `GET /api/v1/memories` are
published, typed contracts in the public SDK — the same definitions
Core's own parsers consume, so a gateway or client generator can track
one source instead of mirroring Core by hand:

- `rigplane.CONTROL_WS_QUERY_KEYS` (`{"controller_role", "state_delta"}`),
  `rigplane.ControllerRole` (`Literal["primary", "auxiliary"]`) and
  `rigplane.ControlWsQuery` for the control WebSocket;
- `rigplane.MEMORIES_QUERY_KEYS` (`{"count", "group", "start"}`) and
  `rigplane.MemoriesQuery` for the memory list.

Each contract type has two acceptance levels. `accept(query)` is Core's
own parse, lenient for released clients: keys outside the allowlist are
ignored, and on `/api/v1/ws` a `state_delta` value other than exactly
`"2"` selects delta version 1 (it degrades, it is not refused) while a
repeated `controller_role` is a 400. `parse(query)` is the strict
contract a gateway may enforce — only the listed keys, each at most
once, `controller_role` in `{"primary", "auxiliary"}`, `state_delta`
exactly `"2"` when present, and for memories integer values with `count`
within `1..50` — returning `None` for anything outside it. The strict
parse still defaults absent keys the way Core accepts them; a gateway
that requires a key applies a deliberately stricter policy on top.

### Memory list entries (MOR-6209)

`GET /api/v1/memories` answers one page of the radio's stored channels
(`src/rigplane/web/memory_api.py: MemoryPagePayload`). Every entry carries
`status`: `stored` is a decoded record, `empty` is the radio's own "nothing
here" answer for that address, and `unreadable` is a slot the radio answered
but whose record cannot be decoded — it carries only its address, with
`empty` false, and the rest of the page is still read. The page carries
`fields`: what a stored record of this radio carries, so the window hides
the columns whose names are absent (an Icom record without shift or DTCS, a
Yaesu record with a tone mode but no tone values). A client treats a
`status` it does not know as `unreadable`, skips a `fields` name it does
not know, and never offers an unreadable slot as a free slot. Older servers
send neither key: the window then derives the status from `empty` and shows
the columns that carry values
(`frontend/src/lib/types/memory-list.ts: MemoryEntryDto, MemoryPageDto`).

### Keepalive

The `/api/v1/ws` and `/api/v1/scope` routes answer a JSON
`{"type":"ping"}` text frame with `{"type":"pong"}`. The handlers are
`src/rigplane/web/handlers/control.py: ControlHandler._handle_text` and
`src/rigplane/web/handlers/scope.py: ScopeHandler._handle_control`.
`/api/v1/audio` handles audio control messages instead.

Scope clients must send an explicit source/view/width/rate subscription
before receiving binary frames. See [Scope subscriptions](scope.md#websocket-subscriptions)
for the JSON request, granted response and v2 header. There is no implicit
default source or separate audio FFT endpoint.

### Multi-client sessions and TX ownership

Every client may read state, scope and audio, and any client may command the radio. Between clients the server enforces one rule: one transmitter holder at a time. Whoever keys holds TX until it is released; keying from anyone else is refused. The server authenticates no client: a controller session key correlates one client's channels and is not a credential.

- `GET /api/v1/controller` reports the controller `mode` and the route's `ptt_style`. `latch` allows a managed `transmit_on` request. `momentary` uses press and release on the control channel. The WebRTC `api` channel always reports `momentary`. HTTP (including paired LAN) reports `latch` in local mode and `momentary` in exclusive remote mode. `force_off` is available on both routes. A read that carries `X-RigPlane-Controller` is refused with `403 {"error": "controller_invalid"}` for an unknown or ended key, so a page can ask whether its own grant is still held without re-sending it on an upgrade.
- `POST /api/v1/controller` with `{"kind": "browser"}` or `{"kind": "pro"}` opens a session (`201` with `controller_key`, `generation`, `ttl_ms` 6000 and `heartbeat_ms` 2000). Any number of sessions may exist.
- WebSocket channels join a session with the subprotocol `rigplane-controller-v1.<controller_key>`. The session's first `/api/v1/ws` channel is its primary (`controller_role=primary`, the default) and sends `{"type": "controller_heartbeat"}` every 2 s; further channels are auxiliaries (`controller_role=auxiliary` on `/api/v1/ws`; `/api/v1/audio` and `/api/v1/scope` always). An HTTP request acts for the session when it carries `X-RigPlane-Controller: <controller_key>`. An unknown or ended key is refused with `403 {"error": "controller_invalid"}`; `DELETE /api/v1/controller` with the header ends the session.
- The session owns the TX it keys: `ptt_on` from any of its control channels, and `transmit_on` on `POST /api/v1/managed-transmit/command` sent with its header. While one owner holds TX, `ptt_on` and `transmit_on` from any other owner are rejected (`transmit_on` answers `409`), and `send_cw_text`, `set_vox` with `on` not `false`, and `set_tuner_status` with `value` 2 and `set_break_in` with `mode` not 0 are refused with `controller_tx_unsupported`, and refused again if another owner keys before they run. `force_off` is accepted from anyone.
- While no owner holds or owes TX, a TX the radio's PTT readback reports is never keyed over, whoever keyed the radio. `ptt_on` and `transmit_on` from anyone are refused with `radio_tx_unowned` (`transmit_on` answers `409`); so are `send_cw_text`, `set_vox` with `on` not `false`, `set_tuner_status` with `value` 2 and `set_break_in` with `mode` not 0, when received and again when they run. Over rigctld, `T 1` and `U VOX 1` answer `RPRT -9`. `force_off` is never refused: it unkeys whoever keyed, the operator's own TX included. `stop_cw_text` is not refused. Core's own CW text still being sent while no owner holds TX reads the same way, so further CW text is refused until the radio reports RX. Keying works again once the radio reports RX.
- A session ends when its primary channel closes or when its primary sends no heartbeat for 6 s. Closing an auxiliary `/api/v1/ws` channel releases the session's TX only when that channel's own last PTT request was a key (`ptt_on`, or `ptt` with `state` true).
- More than 3.5 s without a heartbeat means the session's link was cut (one lost heartbeat is resent within 3 s). What waited on the control channel arrives in one burst when the link returns, so `transmit_on`, `send_cw_text` and `set_tuner_status` with `value` 2 received in such a gap, or after it until a heartbeat at least 1.5 s later than the one that ended it, are refused with `controller_not_ready` (HTTP `503`). They are judged when received and are not run later. An HTTP request has its own connection and its own resend timer, so one sent during the cut can arrive after the link is proved again, and is then accepted. `ptt_on`, every release and stop, the `/api/v1/rigctl` channel, other commands, and clients without a session or before their first heartbeat are not affected.
- While a session holds TX, TX audio on the WebSocket route `/api/v1/audio` is admitted only from that session's own channel; frames from any other `/api/v1/audio` channel, sessionless ones included, are dropped (logged as `action=dropped_tx_gate_closed`). TX audio over the optional WebRTC `audio` DataChannel is not pinned to the holder.
- The per-client WebSocket limit (9 per channel path) counts a session's channels against that session and sessionless channels against their IP, so clients behind one gateway IP do not evict each other. Channels of the TX holder's session, and the control channel of a sessionless socket that keyed PTT, are never evicted.
- Clients without a session keep the earlier behaviour. Each sessionless control socket is its own TX owner, and the rule above applies to it. Their TX audio is not pinned to their own keying: while a sessionless socket holds TX, any sessionless audio channel may feed it. The bundled web frontend currently connects without a session in local mode. A sessionless `transmit_on` has no owner: a later sessionless `transmit_on` is accepted, a session's is rejected, and no disconnect releases it (`force_off` and the TOT do).

The controller status includes an optional `heartbeat_trace` object
(`src/rigplane/runtime/controller_authority.py: ControllerHeartbeatTrace`).
`active` describes the session selected by a valid controller key on the GET.
A keyless GET returns `active: null` and can read `recent_lapses` after a key
has expired. `recent_lapses` keeps up to five ended sessions, oldest first,
in memory for the lifetime of the station's controller authority.

Each session trace includes the grant's `generation`, the latest five
`handled_heartbeat_gaps_ms` in chronological order, and `last_heartbeat_age_ms`.
The gaps measure consecutive heartbeats accepted from the primary on the
station's monotonic clock. The age is `null` until the station has handled a
heartbeat. Each lapse freezes the age and gaps at session end and adds
`reason` (`expired`, `primary_detached`, `peer_closed`, `released`, `revoked`,
or `mode_changed`). Local-mode sessions can share a generation. Readers should
accept older responses without `heartbeat_trace` and tolerate additional keys
and reason values. The shared reader is
`src/rigplane/runtime/controller_authority.py: decode_controller_heartbeat_trace`.

### rigctl channel (`/api/v1/rigctl`)

A remote CAT client (WSJT-X, a logger) can run the Hamlib rigctld protocol over a WebSocket that joins its session, so its keying and its TX audio belong to the same owner. The channel is served by the bundled rigctld server (`src/rigplane/rigctld/server.py: RigctldServer.open_channel`); only the transport is new (`src/rigplane/web/handlers/rigctl.py`).

- Attach with the session subprotocol `rigplane-controller-v1.<controller_key>` (an auxiliary channel: the session needs its primary). A request without a session is refused before the upgrade with `403 {"error": "controller_session_required"}`; so is any request in the exclusive remote mode. A sessionless rigctld client uses the TCP port instead.
- Each text message carries one or more rigctld command lines; a missing final newline is implied and a line never spans two messages. Each reply comes back as one text message, in command order. A binary message closes the channel (`1003`).
- Commands use the same parser, handler and managed PTT path as a TCP client. `T 1` (or `\set_ptt 1`) keys as the session, so the session's `/api/v1/audio` channel feeds that TX. While a rigctl channel's key is pending or held, another channel in the same session gets `RPRT -9` for keying. Its `T 0` cancels a key of this session that is still waiting (`RPRT 0`); a transmission another rigctl channel keyed goes on, and the `T 0` gets `RPRT -9`. The keying channel can release its key with `T 0` or by closing. The window's PTT release, Stop, and session end can also release it.
- A session can open up to four rigctl channels across WebSocket and WebRTC. Each counts against `max_clients` (10 by default, shared with TCP clients). Exceeding either limit closes the WebSocket with `1013` or returns `rigctl_busy` on the data channel. Lines over 1024 bytes and 300 s of silence close the channel, a configured command rate limit applies, and the WebSocket cap above still applies.
- Available only when the bundled rigctld runs with managed TX (`web` and `station`); otherwise the channel closes with `1008`.

### Optional WebRTC DataChannels

WebRTC is optional and requires the `rigplane[webrtc]` extra (`aiortc`). There
are two gated HTTP signaling routes for the DataChannel transport:

| Method | Path | Status | Gate | Notes |
|-------|------|--------|------|-------|
| `POST` | `/api/v1/transport/webrtc/offer` | experimental transport entrypoint | `WebConfig.webrtc_enabled` / CLI `--webrtc` plus `rigplane[webrtc]` | Stateless client-facing SDP exchange that keeps a live session and returns `{ "status": "ok", "sessionId": "...", "sdp": "...", "type": "answer" }`. |
| `POST` | `/api/v1/transport/webrtc/ice-candidate` | experimental transport entrypoint | `WebConfig.webrtc_enabled` / CLI `--webrtc` plus `rigplane[webrtc]` | Adds a browser `RTCIceCandidateInit` for an existing `sessionId`; `candidate: null` marks end-of-candidates. |

The gated transport path shares the WebSocket handlers. The CAT offerer uses
its own attach and framing contract.

| DataChannel | Reliability | Carries | Handler contract |
|-------------|-------------|---------|------------------|
| `control` | ordered, reliable | text; binary only for `text_deflate` clients | Same JSON control frames as `/api/v1/ws` |
| `api` | ordered, reliable | text attach, then binary | REST requests over the `api` channel framing |
| `scope` | unordered, `maxRetransmits=0` | binary only | Binary scope frames of `/api/v1/scope` |
| `scope-text` | ordered, reliable | text only | Attach frame, ack and JSON frames of `/api/v1/scope` |
| `audio` | unordered, `maxRetransmits=0` | binary only | Binary audio frames of `/api/v1/audio` |
| `audio-text` | ordered, reliable | text only | Attach frame, ack and JSON frames (`audio_start`, ...) of `/api/v1/audio` |
| `rigctl` | ordered, reliable | text only | Versioned CAT attach, admission result and newline-terminated rigctld commands |

The full set is the typed contract `DATA_CHANNELS` (`rigplane.DataChannelSpec`).
The browser's `data_channels` list in `api-channel-wire.json` excludes
`rigctl`. Each scope/audio pair is one connection to its
handler: text goes on the reliable `*-text` channel, binary on the lossy
one, and frames from both arrive at the same handler, so a text command
is never lost. The two channels keep no order between each other. A client
opens one pair per kind at a time; the halves may open in either order,
and frames a half receives before its partner opens are kept. A second
half of the same label while one already waits for its partner is closed
at once, and so is a channel with a label outside the set. Until a channel
is served, at most 64 unread frames are queued; more closes it. On the
four generic attach channels — `control`, `api`, `scope-text` and
`audio-text` — the attach frame is the first text frame, in the generic
format of `ClientChannelParams.to_attach_frame()`, and it is never resent.
A client that adds `"text_deflate": true` to its `control` attach frame may get
a text of 1024 characters or more as a binary message instead: read it with
`rigplane.decode_deflated_text()` (zlib over the UTF-8 text). A station that
does not know the field ignores it, and a client that does not send it only
ever gets text.
A client that adds `"sent_clock": true` to its `control` attach frame sends,
before each of its text messages, one binary message of 8 bytes: its
monotonic milliseconds, unsigned big-endian (see `rigplane.encode_sent_mark`
— it marks the NEXT text message only). Marks sent
before the station's `hello` may be ignored. Use a clock that runs on while the
computer sleeps: after one that stops, fresh commands look old for a minute. The station answers commands the
network cut delayed with `controller_not_ready` instead of running them; see
[stale commands](#stale-commands) below. A station that does not know the
field ignores it, and a client that does not send it keeps today's behaviour
(including the heartbeat gap rule).
`rigctl` attaches differently: its first text frame is the versioned CAT
attach decoded by `ClientChannelParams.from_rigctl_attach_frame()`, shown
under [WebRTC CAT offerer](#webrtc-cat-offerer).

#### WebRTC CAT offerer

1. Parse the `webrtc` block from `GET /api/v1/capabilities` with
   `WebRtcTransportStatus.from_json()` and call `select_rigctl_version()`.
   Proceed only if it returns a version. The station advertises versions
   `1` and `2` when WebRTC CAT is available and omits `rigctl_versions`
   when CAT is unavailable, including on a read-only server with WebRTC
   enabled. The offerer also needs a live primary control channel for the
   same controller session on this peer connection.
2. Open the ordered, reliable `rigctl` DataChannel and send its first text
   frame using `ClientChannelParams.to_attach_frame()` with
   the selected version, the auxiliary role and `state_delta=2`. With
   `rigctl_version=1`, the wire frame is
   `{"type":"attach","v":1,"controller_key":"<session-key>","role":"auxiliary"}`.
   The server decodes it with `ClientChannelParams.from_rigctl_attach_frame()`.
3. Wait for rigctld admission before sending commands. Decode the first
   server text frame with `decode_rigctl_attach_result()`. Success is
   `{"type":"attached","v":1,"channel":"rigctl"}`; refusal is
   `{"type":"attach_error","v":1,"channel":"rigctl","code":"..."}`.
4. Send one or more complete rigctld command lines per text message, with a
   final newline. Replies arrive as text in command order. Binary commands
   and text without a final newline are rejected. With version `2`,
   send one 8-byte binary message carrying the client's monotonic
   milliseconds (unsigned big-endian, see `rigplane.encode_sent_mark`)
   before each text message; commands the network cut delayed then answer
   `RPRT -9` instead of running (see [stale commands](#stale-commands)).
   Version `1` behaves exactly as before.

The codecs are in `rigplane.web.channel_attach`. The tagged
`tests/test_webrtc_attach_path.py` and `tests/test_api_channel_wire_json.py`
pin the attach and wire shapes.

The gated transport routes are default-off. If `WebConfig.webrtc_enabled` is
false, or `aiortc` is missing, they return HTTP `503` with
`code: "webrtc_unavailable"`. The CLI enables the gate with `rigplane --model <MODEL>
web --webrtc` or `rigplane --model <MODEL> station --webrtc` (one shared flag
definition, `src/rigplane/cli/__init__.py: _build_parser._add_webrtc_flags`);
programmatic callers set `WebConfig(webrtc_enabled=True)`.

The offer and ICE routes carry no application credential, the same as every
other route on the listener. Who can reach them is decided by the listener's
bind address: `station` binds `127.0.0.1` unless `--listen` names another
address (`--listen 0.0.0.0` is also rewritten to `127.0.0.1`,
`src/rigplane/cli/__init__.py: _apply_managed_runtime_defaults`), so on a
managed station only processes on the same machine can post an offer. The
Host and Origin checks that apply to every HTTP route also apply here, so a
web page in a local browser cannot post one cross-origin. `web` binds
`0.0.0.0` by default, which makes the routes reachable from the LAN. A
supervisor that relays remote offers to a local station (RigPlane Pro's home
role) is the authenticator for those peers; Core does not authenticate them.

The `api` data channel does not serve the WebRTC signalling routes
(`src/rigplane/web/api_channel.py: API_CHANNEL_SIGNALLING_PREFIX`): a request
for them over the channel answers 404, so a peer cannot open another peer
connection through the session it already has.

`/api/v1/info` exposes `capabilities.hasWebrtc` (aiortc importable and the
radio has audio); it does not show whether the routes are enabled.
`/api/v1/capabilities` includes a `webrtc` block whose `available` (aiortc
importable) and `enabled` (`WebConfig.webrtc_enabled`) fields are the two
conditions the `/api/v1/transport/webrtc/*` routes check.

#### Stale commands

After a network cut of 1-5 s, everything that waited in the data channels
arrives in one burst. Frequency, mode and PTT commands up to seconds old
must not run; a fresh command must never be refused on a healthy, lossy or
quiet link. The rule is per peer connection. It is a break when nothing was
received for 0.5 s from a peer that is being sent audio or spectrum, or for
2.0 s from any peer; the break ends when something is received again. (A station
that itself stands still for 2 s sees a break too: what waited is just as old.) A command is
stale when its send time is before the end of the latest break, it was
received at or after that end, and its age is 0.3 s or more. Age is
`(arrival - stamp) - offset`, where `stamp` is the client's own monotonic
milliseconds and `offset` the smallest `(arrival - stamp)` seen from the
peer in the last 60 s (a window, because clocks drift). No clock comparison
between machines happens.

A first stamp has no earlier one to compare with. The message then counts as one
without a stamp, but within 2 s after a break it is stale: it may have waited in it.
This is the one case in which a fresh command can be refused: a lossy link can be
silent for over 2 s while a session is being set up, and the first commands after
that are refused although nothing was cut.

A stamped command is judged when it arrives (an `api` request when its `HEAD` and
again when its `END` arrives: stale once is stale): `control` commands (except
reads, transmission ends and stops) are refused with `controller_not_ready`
(a stale `ptt_on` registers no waiting key, cancels nothing and ends
nothing); `api` POST commands are refused with HTTP 503
`controller_not_ready`, except `POST /api/v1/controller` and reads, and
except a body that only ends a transmission or stops one; `rigctl` v2
writes (including `T 1`) answer `RPRT -9`. Releases and stops are never
refused, delayed or dropped, and a held PTT that survives a break stays
held. Each refusal is logged once as a warning with the command name and
its age in ms. For a stamped message this rule replaces the heartbeat gap rule;
messages without a stamp and HTTP over TCP keep the heartbeat gap rule.

#### Optional session-ended observation

An offer may include `correlation_id`: an opaque string of at most 128 ASCII
characters from `[A-Za-z0-9._:-]` (the empty string is allowed). Core echoes it
unchanged in the terminal event, including `""` for an empty-string ID, and never
interprets it. An invalid value is rejected at the HTTP offer edge with HTTP 400
and the existing typed `WebRtcRequestError` code `sdp_error`. A missing or null
ID produces no event;
`WebRtcOffer.to_json()` omits a null ID, preserving the old offer shape. The
offer response keeps its existing fields.

On `/api/v1/ws`, subscribe with `{"type":"subscribe","streams":["events"]}`.
This subscription sends no state: the full state goes out once when the socket
opens. Name `"state"` in `streams` to get a full state again.
After completed peer teardown, a correlated offer emits one event:

```json
{"type":"event","name":"webrtc_session_ended","data":{"correlation_id":"peer_7:a.b-c","ended_at":1795737600,"reason":"close_requested","ever_connected":true,"path":"unknown"}}
```

`ended_at` is Unix seconds as an integer, sampled after teardown. `ever_connected`
records whether the peer ever entered `connected`, even if it later disconnected.
`path` currently always reports `unknown`. The producer's
`WebRtcPath` vocabulary reserves `direct` and `relay` alongside `unknown`.

The initiating reason survives later peer-close callbacks. These reason strings
are stable public API; receivers retain unknown future `reason` and `path` values
as strings and ignore unknown event fields:

| Reason | Meaning |
|--------|---------|
| `peer_failed` | The peer connection entered `failed`. |
| `peer_closed` | The peer connection entered `closed`. |
| `negotiation_failed` | SDP negotiation failed. |
| `close_requested` | A caller requested this session's close. |
| `all_sessions_closed` | A caller requested `close_all`, including server shutdown. |
| `turn_allocation_lost` | TURN reported an allocation mismatch or the ChannelBind or Refresh could not recover within its retry budget. |
| `turn_credentials_expired` | TURN rejected the authenticated ChannelBind or Refresh with 401 after a nonce refresh. |

For either TURN reason, obtain fresh TURN credentials and submit a new SDP offer
through `POST /api/v1/transport/webrtc/offer`. The old peer is already closed
when the event is emitted.

Delivery is best-effort: the event may be dropped when the events queue is full,
is never retried, and never blocks teardown. There is no additional queue, replay,
or reliable-delivery guarantee. Closing all sessions emits one event per
correlated session whose teardown completes; a failed teardown emits none.
A single caller cancellation while awaiting peer close is re-raised only after
that peer's teardown and event emission attempt complete.

The shared producer/consumer definitions are
`src/rigplane/web/transport/webrtc_contract.py: WebRtcSessionEnded`,
`WebRtcSessionEndReason`, and `WebRtcOffer`, re-exported from `rigplane`.
Production and delivery are implemented by
`src/rigplane/web/transport/webrtc_session.py: _Session._settle_gather_and_close`
and `src/rigplane/web/server.py: WebServer.broadcast_event`; regressions are in
`tests/test_webrtc_session_ended.py` and `tests/test_webrtc_public_contracts.py`.

### Structured Command Surface

`/api/v1/ws`, `POST /api/v1/commands`, and
`POST /api/v1/commands/batch` use the same structured command names and
`params` objects. For example, `set_freq` and `set_mode` mean the same thing
over WebSocket, single-command HTTP, and batch HTTP.

The current public docs include common command examples in
[Web UI: Common commands](../guide/web-ui.md#common-commands), and lower-level
Python/CI-V command examples in [CI-V Commands](../guide/commands.md). The full
machine-readable HTTP/WS command catalog — every command name, parameter shape,
capability gate, and batch-eligibility flag — is published in
[HTTP / WebSocket Command Catalog](command-catalog.md).

The catalog documents the current command surface. A route or command is not a
stable API contract solely because it appears there; stability still comes from
explicit promotion into `rigplane.web.api_contract`.

#### Audio retry

After the audio recovery `failed` event, a client can request another bounded
repair episode without replacing its RX subscription:

```json
{"type":"cmd","id":"retry-1","name":"audio_retry","params":{}}
```

Send this envelope on `/api/v1/ws`, or send its `name`, `id`, and `params`
fields to `POST /api/v1/commands`. The command bypasses the radio command
queue and is not eligible for command batches. It is allowed in read-only
mode. It has no required parameters; `receiver` is tolerated and ignored
because repair belongs to the shared audio session.

The normal response envelope has `ok: true` and a `result` typed by
`src/rigplane/web/api_contract.py: AudioRetryResult`:

| Result | Meaning |
|--------|---------|
| `{"accepted":true}` | A repair task was accepted or joined. |
| `{"accepted":false,"reason":"unsupported"}` | The backend does not implement the optional retry capability. |
| `{"accepted":false,"reason":"not_applicable"}` | The retry capability declined repair in the current state. |

The `reason` vocabulary is closed by
`src/rigplane/web/api_contract.py: AudioRetryRefusalReason` and omitted when
accepted. `src/rigplane/runtime/radio.py: IcomRadio.retry_audio` requires LAN
audio, existing RX demand, a connected control session, and no TX demand or
active audio TX leg. A retry during TX returns `not_applicable`. An explicit
retry renews a spent episode; concurrent calls join the active repair. Its reply
returns after starting or joining the radio-owned task, without waiting for
repair completion. Acceptance does not establish fresh RX frames. Keep
observing audio recovery events and received audio for the outcome.
The existing `no_radio` envelope error still applies when
no radio is configured.

Dispatcher and outage regression coverage is in
`tests/test_audio_rebuild_demand.py: test_audio_cut_returns_with_one_retry_after_failed`
and `tests/test_audio_rebuild_demand.py: test_web_audio_retry_refuses_when_repair_preconditions_missing`.
Receive-loop coverage is in
`tests/test_audio_rebuild_demand.py: test_control_run_receives_while_audio_retry_connect_is_pending`;
TX refusal coverage is in
`tests/test_audio_rebuild_demand.py: test_audio_retry_refuses_transmitting_without_replacing_reader`.

### Internal And Diagnostic Surface

Browser static files, `src/rigplane/web/static*`, handler class names, queue
shapes, diagnostic upload routes, EiBi/Band Plan helpers, and DX cluster helper
routes are not the Pro supervisor contract unless they are promoted into
`rigplane.web.api_contract`.

---

## `GET /healthz`

Process liveness probe for local supervisors.

```json
{
  "status": "ok",
  "pid": 12345,
  "version": "3.0.1"
}
```

## `GET /readyz`

Station readiness probe. Returns HTTP `200` when the attached radio is ready
and HTTP `503` while the process is alive but the station is not ready.

```json
{
  "status": "ready",
  "radioReady": true
}
```

While the first LAN connect waits out a busy session reject, the probe
returns HTTP `503` with a `session_busy` reason and the hold's retry
number in `retryInSeconds` — the live cooldown remainder while a
re-login waits, else the hold's cooldown between attempts (pinned by
`test_web_serves_session_busy_during_startup_busy_hold`,
`test_not_ready_between_busy_passes_keeps_the_hold_retry_number` and
`test_busy_retry_number_inside_cooldown_is_the_live_remainder`):

```json
{
  "status": "not_ready",
  "radioReady": false,
  "reason": "session_busy",
  "retryInSeconds": 30.0
}
```

## `GET /api/v1/runtime`

Machine-readable runtime status for managed local supervisors and diagnostics.

The additive `scopePipeline` field carries source and engine measurements plus
`event_loop_lag_max_s`, or `null` when no IQ source exists. Its wire contract is
`src/rigplane/web/api_contract.py: RuntimeMeasurementsPayload`; the server and
bench share `src/rigplane/web/runtime_contract.py: encode_runtime_measurements`
and `decode_runtime_scope_pipeline`. Older servers may omit the field.
`tests/web/test_s0_pipeline_endpoints.py` exercises the HTTP/WS status and
support ZIP paths.

```json
{
  "pid": 12345,
  "uptimeSeconds": 12.3,
  "version": "3.0.1",
  "bind": { "host": "127.0.0.1", "port": 8080 },
  "logPath": "/Users/me/Library/Caches/rigplane/logs/rigplane.log",
  "authRequired": false,
  "backend": "rigplane",
  "radio": {
    "model": "IC-7610",
    "connected": true,
    "controlConnected": true,
    "radioReady": true
  },
  "station": {
    "readiness": "ready_with_radio",
    "radioAvailable": true,
    "backend": "rigplane",
    "authRequired": false,
    "message": "Station server is ready with an attached radio."
  },
  "rigctld": {
    "enabled": true,
    "address": "127.0.0.1:4532"
  },
  "bridge": {
    "enabled": false,
    "running": false
  },
  "process": {
    "rssBytes": 187654144,
    "openFds": 41,
    "threads": 6,
    "asyncioTasks": 23,
    "reconnectsTotal": 0
  },
  "lastError": null
}
```

`process` carries process metrics, read when the request is served
(`server.py: WebServer._runtime_process_payload`). A value the platform cannot
report is `null`.

| Field | Source |
|---|---|
| `rssBytes` | Current resident set size in bytes: from `/proc/self/statm` on Linux, from `proc_pidinfo` (`PROC_PIDTASKINFO`, `pti_resident_size`) on macOS; `null` where neither is available (for example Windows). |
| `openFds` | Open file descriptors listed in `/proc/self/fd` or `/dev/fd`; `null` where neither can be listed (Windows). |
| `threads` | Python threads, `threading.active_count()`. |
| `asyncioTasks` | Unfinished tasks on the server's event loop, `asyncio.all_tasks()`. |
| `reconnectsTotal` | Link-loss episodes since the relevant component was created. LAN radios count `reconnecting` edges reported to `WebServer._on_reconnect_status`. Serial CI-V radios count CONNECTED-to-RECONNECTING edges in `_IcomSerialRadioBase._count_serial_link_episode` (called from `_declare_serial_link_down` and `soft_reconnect`). Yaesu CAT radios count the first reconnect after the last successful exchange in `TransportStats.record_reconnect_attempt` (exposed as `YaesuCatRadio.serial_reconnects_total`). `null` when the radio has neither source — no started LAN watchdog and no serial episode counter. |

## `POST /api/v1/commands`

HTTP command envelope for automation clients that do not need WebSocket
delivery. The command names and `params` match the `/api/v1/ws` command channel.
The endpoint answers only after the command executes, returning the
command's `result` object in an `{ok, name, result}` envelope (plus `id`
when the request has one) — the same body `ControlHandler._enqueue_command`
returns for that request. When the poller reports the write refused, the
endpoint answers HTTP `409` with `error: "radio_nak"`; a command the poller
never settles answers HTTP `504` with `error: "command_timeout"`. Writes the
backend sends without waiting for a reply (such as the `CoreRadio` AF/RF
level, mode and power writes in `runtime/radio.py`) still answer `200` when
the radio NAKs them, because the NAK is never observed.

Request:

```json
{
  "id": "button-1",
  "name": "set_freq",
  "params": { "freq": 144030000, "receiver": 0 }
}
```

Response:

```json
{
  "id": "button-1",
  "ok": true,
  "name": "set_freq",
  "result": { "freq": 144030000, "receiver": 0 }
}
```

`id` is optional and echoed when present. Unknown command names and malformed
parameters return HTTP `400`. Read-only mode rejects transmit commands with
HTTP `403`.

Low-level CI-V escape hatch:

```json
{
  "id": "display-type-b",
  "name": "send_civ",
  "params": {
    "command": 26,
    "sub": 5,
    "data": "015301"
  }
}
```

`send_civ` is for Icom/vendor-specific commands that are not yet exposed as
structured RigPlane commands. `command` and `sub` are byte values from `0` to
`255`; `sub` may be omitted. `data` is an even-length hexadecimal string. The
HTTP command waits for the poller to execute the CI-V write through the
same single-owner command queue, but does not return CI-V response bytes or
claim readback verification. `wait_response` is rejected when `true`; use
`POST /api/v1/civ/transaction` when the caller needs an ACK, NAK, or data
response.

## `POST /api/v1/civ/transaction`

Scoped raw CI-V transaction endpoint for local automation that needs a
deterministic radio response. This endpoint bypasses the normal
`RadioPoller` command queue, claims the CI-V stream while the transaction is
active, and releases that claim on success, NAK, timeout, error, or
cancellation. It uses the existing runtime CI-V receive pump and request
tracker; it does not create a second raw listener path.

Request:

```json
{
  "id": "display-type-b",
  "command": 26,
  "sub": 5,
  "data": "015301",
  "expect": "ack",
  "timeout_ms": 1000
}
```

`command` and `sub` are byte values from `0` to `255`; `sub` may be omitted.
`data` is an even-length compact hexadecimal string. `expect` is optional on this
endpoint and defaults to `"data"`; when present it must be one of:

| Value | Behavior |
|-------|----------|
| `"none"` | Send the raw CI-V frame and return `status: "sent"` without waiting |
| `"ack"` | Wait for the next CI-V ACK or NAK and return `status: "ack"` or `"nak"` |
| `"data"` | Wait for the matching data response for the request command/sub |

`timeout_ms` is optional and must be positive when present. All waits are
bounded by the timeout.

Python example:

```python
import json
import urllib.request

base_url = "http://127.0.0.1:8080"

payload = {
    "id": "display-type-b",
    "command": 26,
    "sub": 5,
    "data": "015301",
    "expect": "ack",
    "timeout_ms": 1000,
}

request = urllib.request.Request(
    f"{base_url}/api/v1/civ/transaction",
    data=json.dumps(payload).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)

with urllib.request.urlopen(request, timeout=5) as response:
    result = json.load(response)

if not result["ok"]:
    raise SystemExit(result)
```

ACK response:

```json
{
  "id": "display-type-b",
  "ok": true,
  "status": "ack",
  "result": {
    "frame": "FEFEE0A2FBFD",
    "command": 251,
    "sub": null,
    "data": ""
  }
}
```

NAK response uses HTTP `200` with deterministic failure JSON:

```json
{
  "ok": false,
  "status": "nak",
  "error": "radio_nak",
  "result": {
    "frame": "FEFEE0A2FAFD",
    "command": 250,
    "sub": null,
    "data": ""
  }
}
```

Errors:

| HTTP | Error | Meaning |
|------|-------|---------|
| `400` | `invalid_request` | Malformed command/sub/data/expect/timeout |
| `403` | `read_only` | Server is running in read-only mode |
| `409` | `unsupported_command` | Active backend does not expose raw CI-V transactions |
| `409` | `civ_owner_conflict` | Another external CAT/transaction owner already owns the CI-V stream |
| `503` | `no_radio` | No radio backend is configured |
| `504` | `transaction_timeout` | Expected ACK/data response did not arrive before timeout |

Use this endpoint only for model-specific commands where callers need the
wire-level result. Keep normal profile/control automation on
`/api/v1/commands` or `/api/v1/commands/batch`.

## `POST /api/v1/commands/batch`

Stateless ordered batch apply for local automation. RigPlane does not store,
name, schedule, or share batches in Core. Clients send the full sequence on
each request.

Use this endpoint when an external controller needs one ordered profile
switch: tune frequency, select mode/filter, adjust levels, switch
audio/data state, recall memory, query model-specific CI-V state, or apply
other supported operations as one ordered operation.

Batch steps are validated and executed in request order. Legacy command steps
are placed on an exact-order command-queue lane, and the HTTP handler waits for
the poller/backend to finish that step before advancing to the next step.
Raw CI-V transaction steps execute through `send_civ_transaction()` outside
`RadioPoller`; the handler still waits for each transaction result before
considering the next request step. Repeated commands are not deduplicated
inside the ordered lane.

Maximum batch size is 128 steps. Legacy command steps use a 10 second
execution timeout. Raw CI-V transaction steps use `timeout_ms` when present,
otherwise the same 10 second default. If the radio link is slow or
disconnected, the failing step is reported and later steps are skipped unless
`continue_on_error` is `true`.

Batch steps can use either shape:

- legacy command steps: `{ "name": "set_freq", "params": { ... } }`;
- response-capable raw CI-V transaction steps:
  `{ "type": "raw_civ_transaction", ... }`.

`send_civ` remains the fire-and-forget raw CI-V command. It is queued like
other legacy command steps, returns the command parameters that were accepted,
does not wait for ACK/data/NAK frames, and still rejects `wait_response=true`.
Use a `raw_civ_transaction` step when the caller needs the radio's wire-level
ACK, NAK, or data response inside the ordered batch.

Data flow:

```mermaid
flowchart LR
  Client["curl / Python / MQTT gateway"] --> HTTP["POST /api/v1/commands/batch"]
  HTTP --> Validate["Validate JSON and command params"]
  Validate --> Dispatch["Legacy command or raw transaction step"]
  Dispatch --> Queue["CommandQueue.put_ordered"]
  Dispatch --> Transaction["CoreRadio.send_civ_transaction"]
  Queue --> Poller["radio poller drains queue"]
  Poller --> Backend["LAN / serial / CAT backend"]
  Transaction --> Backend
  Backend --> Radio["physical radio"]
  Poller --> Result["per-step future result"]
  Transaction --> Result
  Result --> HTTP
```

Request:

```json
{
  "id": "vara-fm",
  "continue_on_error": false,
  "steps": [
    { "name": "set_freq", "params": { "freq": 144030000 } },
    {
      "name": "send_civ",
      "params": { "command": 26, "sub": 5, "data": "015301" }
    },
    {
      "type": "raw_civ_transaction",
      "id": "display-type-query",
      "command": 26,
      "sub": 5,
      "data": "0153",
      "expect": "data",
      "timeout_ms": 250
    },
    {
      "type": "raw_civ_transaction",
      "id": "display-type-apply",
      "command": 26,
      "sub": 5,
      "data": "015301",
      "expect": "ack"
    },
    {
      "name": "set_mode",
      "params": { "mode": "FM" }
    }
  ]
}
```

Raw CI-V transaction step fields:

| Field | Required | Meaning |
|-------|----------|---------|
| `type` | yes | Must be `"raw_civ_transaction"` |
| `command` | yes | CI-V command byte, `0` through `255` |
| `expect` | yes | `"none"`, `"ack"`, or `"data"` |
| `id` | no | Caller-owned value echoed in this step's result |
| `sub` | no | CI-V subcommand byte, `0` through `255` |
| `data` | no | Compact even-length hexadecimal string; response hex is uppercase |
| `timeout_ms` | no | Positive finite timeout in milliseconds for this transaction step |

Successful response:

```json
{
  "id": "vara-fm",
  "ok": true,
  "results": [
    {
      "index": 0,
      "name": "set_freq",
      "ok": true,
      "status": "executed",
      "result": { "freq": 144030000, "receiver": 0 }
    },
    {
      "index": 1,
      "name": "send_civ",
      "ok": true,
      "status": "executed",
      "result": {
        "command": 26,
        "sub": 5,
        "data": "015301",
        "wait_response": false
      }
    },
    {
      "index": 2,
      "type": "raw_civ_transaction",
      "id": "display-type-query",
      "ok": true,
      "status": "response",
      "result": {
        "frame": "FEFEE0A21A05015301FD",
        "command": 26,
        "sub": 5,
        "data": "015301"
      }
    },
    {
      "index": 3,
      "type": "raw_civ_transaction",
      "id": "display-type-apply",
      "ok": true,
      "status": "ack",
      "result": {
        "frame": "FEFEE0A2FBFD",
        "command": 251,
        "sub": null,
        "data": ""
      }
    },
    {
      "index": 4,
      "name": "set_mode",
      "ok": true,
      "status": "executed",
      "result": { "mode": "FM", "receiver": 0 }
    }
  ]
}
```

`expect: "none"` sends one CI-V frame and returns `status: "sent"` without
waiting for a radio frame. `expect: "ack"` waits for ACK or NAK.
`expect: "data"` waits for the matching data response, while a fresh NAK still
returns `status: "nak"` and `error: "radio_nak"`.

NAK failure with skipped later steps:

```json
{
  "ok": false,
  "results": [
    {
      "index": 0,
      "type": "raw_civ_transaction",
      "ok": false,
      "status": "nak",
      "error": "radio_nak",
      "message": "radio returned CI-V NAK",
      "result": {
        "frame": "FEFEE0A2FAFD",
        "command": 250,
        "sub": null,
        "data": ""
      }
    },
    {
      "index": 1,
      "name": "set_mode",
      "ok": false,
      "status": "skipped",
      "error": "skipped_after_failure",
      "message": "skipped after earlier batch failure"
    }
  ]
}
```

Set `continue_on_error` to `true` to keep applying later valid steps after a
validation, timeout, or execution failure. When present, `continue_on_error`
must be a JSON boolean at the batch root. A transaction step-level
`continue_on_error` field is invalid. Raw CI-V transaction failures that obey
the continuation rule include `nak`, `timed_out`, `owner_conflict`,
`unsupported`, `read_only`, `no_radio`, `failed_validation`, and
`failed_execution`. Commands marked `Batch: No` in the command catalog, such
as `send_cw_text`, read-only getter commands, and direct helper operations, are
rejected in batches with `unsupported_in_batch`; use
`POST /api/v1/commands` for those one-off calls.

Timeout with `continue_on_error: true`:

```json
{
  "ok": false,
  "results": [
    {
      "index": 0,
      "type": "raw_civ_transaction",
      "ok": false,
      "status": "timed_out",
      "error": "transaction_timeout",
      "message": "raw CI-V transaction timed out"
    },
    {
      "index": 1,
      "name": "set_mode",
      "ok": true,
      "status": "executed",
      "result": { "mode": "FM", "receiver": 0 }
    }
  ]
}
```

Other raw CI-V transaction step failures use these per-step `status` and
`error` values:

| Case | `status` | `error` |
|------|----------|---------|
| Timeout | `timed_out` | `transaction_timeout` |
| Another CAT/transaction owner is active | `owner_conflict` | `civ_owner_conflict` |
| Backend lacks raw transaction support | `unsupported` | `unsupported_command` |
| Server is read-only | `read_only` | `read_only` |
| No active radio for a transaction-only batch | `no_radio` | `no_radio` |
| Malformed transaction step | `failed_validation` | `invalid_request` or `invalid_step` |
| Runtime failure from `send_civ_transaction()` | `failed_execution` | `transaction_failed` |
| Later step skipped after failure | `skipped` | `skipped_after_failure` |

Unsupported typed batch steps are handled separately from malformed
`raw_civ_transaction` steps. If a step has `type` present, the type is not
supported, and no legacy `name` is present, that step returns
`status: "failed_validation"` with `error: "unknown_step_type"`.

If a queued step is not consumed by the poller before the step timeout, the
result status is `timed_out` with error `command_timeout`. Unconsumed timed-out
steps are cancelled before execution. If a batch mixes legacy command steps
with raw transaction steps and no radio is configured, the endpoint keeps the
legacy behavior and returns HTTP `503 no_radio` before per-step execution.

### Profile-Switching Example

Core treats a radio profile as a caller-owned batch, not as stored server
state. Core does not store, name, schedule, or share profiles; callers own any
batch/profile catalog they build. This keeps the open-core API generic while
still supporting local Stream Deck, MQTT, shell, and Python automation.

Example IC-9700-style local batches:

```json
{
  "vara-fm": {
    "id": "vara-fm",
    "steps": [
      { "name": "set_freq", "params": { "freq": 144030000, "receiver": 0 } },
      { "name": "set_mode", "params": { "mode": "FM", "receiver": 0 } },
      { "name": "set_data_mode", "params": { "mode": 1, "receiver": 0 } },
      { "name": "set_data1_mod_input", "params": { "source": 3 } },
      { "name": "set_usb_mod_level", "params": { "level": 72 } },
      { "name": "set_af_level", "params": { "level": 72, "receiver": 0 } },
      { "name": "set_squelch", "params": { "level": 0, "receiver": 0 } }
    ]
  },
  "fm-voice": {
    "id": "fm-voice",
    "steps": [
      { "name": "set_mode", "params": { "mode": "FM", "receiver": 0 } },
      { "name": "set_data_mode", "params": { "mode": 0, "receiver": 0 } },
      { "name": "set_data_off_mod_input", "params": { "source": 0 } },
      { "name": "set_af_level", "params": { "level": 50, "receiver": 0 } }
    ]
  }
}
```

For `set_data_mode`, HTTP/WS params use the numeric DATA mode value from the
active radio profile, not an `enabled` boolean. The current IC-9700 profile
defines `0 = OFF`, `1 = DATA`. Its modulation input source values are
`0 = MIC`, `1 = ACC`, `2 = MIC+ACC`, `3 = USB`, and `4 = MIC+USB`.

Actual command availability depends on the active radio profile and backend.
Fetch `/api/v1/capabilities` before enabling buttons or publishing a reusable
profile.

### Automation Examples

Check capabilities before building model-specific batches. The capability
payload tells clients which receivers, modes, filters, audio controls, and
feature toggles are available on the active radio:

```bash
curl http://127.0.0.1:8080/api/v1/capabilities
```

Prefer structured commands whenever a command exists. Use `send_civ` for
vendor-specific CI-V that is not yet abstracted, such as display/menu settings.
It still lets RigPlane own the radio connection, queueing, pacing,
and safety checks; it just does not return response bytes.

Python example:

```python
import json
import urllib.request

base_url = "http://127.0.0.1:8080"

batch = {
    "id": "vara-fm",
    "steps": [
        {"name": "set_freq", "params": {"freq": 144030000}},
        {"name": "set_mode", "params": {"mode": "FM"}},
        {"name": "set_data_mode", "params": {"mode": 1}},
        {"name": "set_data1_mod_input", "params": {"source": 3}},
        {"name": "set_usb_mod_level", "params": {"level": 72}},
        {"name": "set_af_level", "params": {"level": 72}},
    ],
}

body = json.dumps(batch).encode("utf-8")
request = urllib.request.Request(
    f"{base_url}/api/v1/commands/batch",
    data=body,
    headers={"Content-Type": "application/json"},
    method="POST",
)

with urllib.request.urlopen(request, timeout=30) as response:
    result = json.load(response)

if not result["ok"]:
    raise SystemExit(result)
```

Minimal MQTT gateway sketch:

```python
import json
import urllib.request

import paho.mqtt.client as mqtt

RIGPLANE_URL = "http://127.0.0.1:8080"

BATCHES = {
    "vara-fm": {
        "id": "vara-fm",
        "steps": [
            {"name": "set_freq", "params": {"freq": 144030000}},
            {"name": "set_mode", "params": {"mode": "FM"}},
            {"name": "set_data_mode", "params": {"mode": 1}},
            {"name": "set_data1_mod_input", "params": {"source": 3}},
            {"name": "set_usb_mod_level", "params": {"level": 72}},
        ],
    },
    "fm-voice": {
        "id": "fm-voice",
        "steps": [
            {"name": "set_mode", "params": {"mode": "FM"}},
            {"name": "set_data_mode", "params": {"mode": 0}},
            {"name": "set_data_off_mod_input", "params": {"source": 0}},
            {"name": "set_af_level", "params": {"level": 50}},
        ],
    },
}


def post_batch(batch: dict) -> None:
    body = json.dumps(batch).encode("utf-8")
    request = urllib.request.Request(
        f"{RIGPLANE_URL}/api/v1/commands/batch",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        result = json.load(response)
    if not result["ok"]:
        print("RigPlane batch failed:", result)


def on_message(client, userdata, message) -> None:
    profile_name = message.payload.decode("utf-8").strip()
    batch = BATCHES.get(profile_name)
    if batch is not None:
        post_batch(batch)


client = mqtt.Client()
client.on_message = on_message
client.connect("127.0.0.1", 1883)
client.subscribe("radio/profile")
client.loop_forever()
```

## `GET /api/v1/station`

Friendly station-server status for desktop supervisors and setup tools.

```json
{
  "schema": "rigplane.station.status.v1",
  "service": "rigplane",
  "kind": "station_server",
  "version": "3.0.1",
  "displayName": "IC-7610",
  "instanceId": null,
  "baseUrl": "http://127.0.0.1:58421",
  "healthUrl": "http://127.0.0.1:58421/healthz",
  "readinessUrl": "http://127.0.0.1:58421/readyz",
  "runtimeUrl": "http://127.0.0.1:58421/api/v1/runtime",
  "stationUrl": "http://127.0.0.1:58421/api/v1/station",
  "station": {
    "readiness": "ready_with_radio",
    "radioAvailable": true,
    "backend": "rigplane",
    "authRequired": false,
    "message": "Station server is ready with an attached radio."
  },
  "radio": {
    "model": "IC-7610",
    "connected": true,
    "controlConnected": true,
    "radioReady": true
  }
}
```

Current readiness values are:

- `ready_with_radio`
- `radio_powered_off_or_unreachable`
- `no_usb_radio_connected`
- `lan_radio_unsupported_or_not_found`
- `requires_configuration_or_auth`
- `radio_session_busy`
- `operator_disconnected`

`requires_configuration_or_auth` retains its compatibility spelling and refers
to radio target configuration, not an application credential prompt
(`src/rigplane/web/server.py: WebServer._station_readiness_payload`).

UDP discovery responses use the same `rigplane.station.discovery.v1` schema.
Single-station responses keep the same top-level `kind: "station_server"`,
`url`, `urls`, `station`, and `radio` fields. Fleet-aware supervisors can add
an additive `radios` array and set `kind: "station_fleet"` while preserving the
legacy top-level single-radio fields for older clients:

```json
{
  "schema": "rigplane.station.discovery.v1",
  "kind": "station_fleet",
  "url": "http://192.168.1.50:58421",
  "urls": {
    "base": "http://192.168.1.50:58421",
    "station": "http://192.168.1.50:58421/api/v1/station"
  },
  "station": {
    "readiness": "ready_with_radio",
    "radioAvailable": true,
    "backend": null,
    "authRequired": false,
    "message": null
  },
  "radio": {
    "model": "IC-705",
    "connected": true,
    "controlConnected": false,
    "radioReady": true
  },
  "radios": [
    {
      "id": "portable",
      "model": "IC-705",
      "url": "http://192.168.1.50:58421",
      "status": "connected",
      "connected": true
    },
    {
      "id": "base",
      "model": "IC-7610",
      "url": "http://192.168.1.50:58422",
      "status": "available",
      "connected": false
    }
  ]
}
```

Clients that only understand the single-station response should ignore
unknown fields and continue using the top-level `url`/`radio` values. Fleet
clients should prefer `radios[]` when present.

Managed runtimes also emit a single machine-readable startup event to stdout
after the web listener has bound successfully. Supervisors should use this JSON
line as the startup contract instead of parsing the human-readable banner:

```json
{
  "type": "rigplane.runtime.started",
  "pid": 12345,
  "baseUrl": "http://127.0.0.1:58421",
  "healthUrl": "http://127.0.0.1:58421/healthz",
  "runtimeUrl": "http://127.0.0.1:58421/api/v1/runtime",
  "logPath": "/Users/me/Library/Caches/rigplane/logs/rigplane-managed.log"
}
```

### Start-up abort reason codes

When Core refuses to start a half-working server, the process exits with
an error detail ending in the fixed sentence
`Refusing to start a half-working server.` Immediately before that
sentence the detail carries one stable token naming the cause:

`[reason=<code>]`

The `<code>` is a member of the closed `StartupAbortReason` enum
(`src/rigplane/startup_abort.py`). Supervisors map the cause from the
code instead of guessing from the English words; `parse_startup_abort_reason`
extracts it from an exit-detail string and returns `None` when the token
is absent (a message from before this scheme) or the code is unknown:

```python
from rigplane import StartupAbortReason, parse_startup_abort_reason

reason = parse_startup_abort_reason(exit_detail)
```

For a safety-critical read that exhausts the web readiness gate's attempt
budget, managed CLI mode also emits a flushed JSON stdout line with
`type="rigplane.startup.exit"`, `exit_class="exited_with_code"`, `exit_code=1`,
a short `message`, and `critical_read`: `path`, `command` (CI-V hex, e.g.
`"25 00"`), `outcome` (`"refused"` or `"unanswered"`), `attempts` (confirmed
refusals, or unanswered reads including the initial fetch when applicable,
retries, and a dispatched read still in flight when the extra-time cap expires),
and `elapsed_seconds` (total web readiness gate time including retries,
excluding connect/initial fetch and teardown). Unanswered critical reads
receive at most two extra attempts at the existing acquisition cadence,
with a ten-second cap on the extension; the first exhausted bound ends
startup. Refused reads receive no extra budget. Supervisors should retain
these fields independently
of any shortened stderr detail and ignore unknown fields. The human stderr
line and reason token remain available. The shared wire types and tolerant
decoder are `src/rigplane/startup_abort.py: StartupCriticalReadFailure` and
`StartupExitEvent.from_json`; the producer is `src/rigplane/cli/__init__.py:
_run_with_startup_output`. Loopback coverage and timing properties are in
`tests/integration/test_startup_critical_read_lan.py:
test_main_frequency_startup_failure_and_second_start`.

| Code | Producer |
|------|----------|
| `critical_path_unanswered` | start-up gate: safety-critical path unanswered after its attempt budget (`web/web_startup.py`, `_record_critical_startup_defect` default) |
| `declared_read_refused` | declared read the radio refused (`acquisition_scheduler.record_declared_read_failure`, `reason="refused"`; also the start-up gate when a safety-critical path's refusals reach its attempt budget — refusal wins over unanswered) |
| `declared_read_malformed` | declared read answered in another shape (`reason="malformed"`) |
| `declared_read_timeout` | declared read never answered (`reason="timeout"`, incl. the rigctld client's unanswered critical read) |
| `radio_not_ready` | radio not ready at the instant of the check (`runtime/startup_checks.py`) |
| `radio_not_fully_ready` | radio never fully ready within the wait (`runtime/startup_checks.py: wait_for_radio_startup_ready`); the normal web startup check and standalone rigctld startup wait up to the default 5 seconds |

The normal web startup check (`web/web_startup.py: _start_web_server`) and
standalone rigctld startup (`rigctld/server.py: RigctldServer.start`) log the
readiness state on refusal after that wait: `connected`, `radio_ready`,
`control_connected` when available, and CI-V data age and recovery state when
the backend exposes them. Bundled rigctld with `allow_not_ready` keeps its
immediate warning and binds without waiting.

The set is closed: one code per abort cause that exists today, no
per-radio codes. The human text around the token is stable per cause —
the gate's refused abort reads "read refused ..." where its unanswered
abort reads "still unanswered ..." — so prefix/wording fallbacks must
match per cause, and supervisors should map the cause from the code.

---

## `GET /api/v1/info`

Version, model, capability summary, and connection metadata.

`connection.liveness` is also carried by HTTP state and WebSocket state updates.
It contains `lastFrameAgeMs` (response-time age, or `null` without qualified
radio evidence), `staleAfterMs` (backend cadence threshold), and `source`
(`radio`, `simulator`, or `daemon`). Without a radio, the object is `null`.
Identity replies can establish liveness without establishing readiness or
power state. See `runtime_helpers.py: connection_liveness_payload` and
`tests/test_radio_liveness.py`.

For an external rigctld backend, `source` is `daemon` and `lastFrameAgeMs`
remains `null`, including after a successful frequency read. Standard rigctld
returns only values or `RPRT` status; its extended response adds command and
field labels, not physical-read provenance. `get_cache` returns the configured
cache timeout, not evidence of a physical read. Setting that timeout to zero
is insufficient: Hamlib's `rig_get_freq` has unconditional cache paths during
Morse activity and uplink suppression, plus a fallback when a backend returns
zero. This conclusion follows from the
[rigctld protocol and cache commands](https://hamlib.sourceforge.net/snapshots/man1/rigctld.1.html)
and [Hamlib `src/rig.c`: `rig_get_freq`](https://github.com/Hamlib/Hamlib/blob/master/src/rig.c).
`test_rigctld_physical_and_cached_frequency_are_indistinguishable` exercises a
simulated physical read and a byte-identical cached answer; neither carries
client-verifiable freshness. Positive liveness needs a daemon contract binding
a physical-read result to this request and connection generation; this client
has no such supported contract.

`audioReceive` retains RX-start and RX-restoration failures in schema version 1.
Its `failure` is `null` when clear. RX-start failures have `stage` (`rx_start`),
`code` (`core_rx_start_failed`) and `reason`. After the third failed LAN
audio-only repair attempt, the same field carries `stage: rx_recovery`,
`code: core_rx_restore_failed`, and `reason: retries_exhausted`. Successful
re-arming alone does not clear it; fresh RX frames must resume. The retained
fact and WARNING log event `rx_audio_restore_failed` do not require an embedder
callback (`src/rigplane/audio/session.py: AudioSession.mark_rx_restore_failed`,
`src/rigplane/audio/rx_repair.py: RxSilenceRepair._run_audio_silence_repair`,
`src/rigplane/web/handlers/audio.py: AudioBroadcaster.rx_start_status`).
Consumers should tolerate unfamiliar failure codes. Pairing refusals with candidates
add this field to `failure`:

```json
{
  "candidates": [{
    "stableId": "MME|name:USB Audio CODEC",
    "displayName": "USB Audio CODEC",
    "direction": "capture",
    "hostApi": "MME",
    "portAudioIndex": 1,
    "nearRadio": true
  }]
}
```

`direction` is `capture` (RX) or `render` (TX). Candidates cover both directions
because pairing decides RX and TX together
(`src/rigplane/audio/_usb_pairing.py: pair`). `candidates` is omitted when
the failure has no pairing candidates. This is an additive field; the schema
version remains 1 (`src/rigplane/web/handlers/audio.py: AudioBroadcaster.rx_start_status`).
Pass a candidate's `stableId` through the existing `rx_device` / `tx_device`
configuration or `--rx-device` / `--tx-device` flags. Its form is
`HOSTAPI|endpoint-os-id`, or `HOSTAPI|name:PortAudio-device-name` when there
is no unique endpoint name match. Explicit stable ids are resolved against
current enumeration on each open, without automatic pairing; absent or
ambiguous ids raise the existing unknown/ambiguous override error
(`src/rigplane/audio/_usb_pairing.py: candidate_stable_id`,
`src/rigplane/audio/usb_driver.py: _find_by_override`).

Every RX-start failure also carries `detail`: `reason`, the internal reason
behind `reason`, and `candidates`, what the OS lists for the radio:

```json
{
  "reason": "usb_topology_unavailable",
  "detail": {
    "reason": "serial_not_found",
    "candidates": [
      {
        "direction": "capture",
        "hostApi": "MME",
        "nearRadio": false,
        "nameClass": "usb_audio_codec"
      }
    ]
  }
}
```

`detail.reason` comes from one closed vocabulary: the shared pairing rule's own
refusal (`unavailable`, `serial_not_found`, `topology_incomplete`,
`containment_unproven`, `serial_ambiguous`, `no_codec`, `codec_ambiguous`,
`codec_identity_mismatch`, `contested`, `endpoint_names`), the device selection
around it (`override_ambiguous`, `override_not_found`, `no_rx_device`,
`no_tx_device`, `topology_mismatch`), the stream open (`audio_library_missing`,
`open_timeout`, `device_in_use`, `device_access_denied`, `format`), or
`unclassified` when Core has no typed reason
(`src/rigplane/audio/usb_driver.py: classify_audio_start_failure`). One more
value names a known cause behind the `device_in_use` category:
`card_held_not_listed` (MOR-6256) — on Linux the radio's sound card is held by
another program or by the computer's sound system, so PortAudio (which opens
each card to read its capabilities and silently leaves a held one out) never
listed it; what looked like `no_codec`, `override_not_found` or a missing
direction is the held card instead. Receivers
keep a value they do not know. `detail.candidates` is the list the refusal
itself offered, or one taken after the failure through the on-demand candidate
listing of `GET /api/v1/audio/candidates`. It is `null` when no list was taken
(the radio has no USB audio driver, the audio library is missing, the open ran
out of its time bound, or the listing failed) and `[]` when a list was taken
and is empty. Each entry has `direction`, `hostApi`, `nearRadio` and
`nameClass` — the class the radio-name heuristic gives the device name, one of
`usb_audio_codec`, `usb_audio`, `icom`, `yaesu`, `kenwood`, `c_media`,
`cmedia`, `ftdi`, `other` — and never a stable id, a device name or a path, so
a support event may carry it (`src/rigplane/web/handlers/audio.py:
audio_candidate_summary`). The `/api/v1/audio` error frame is unchanged apart
from one additive key: a `device_in_use` frame whose cause says more than the
category also carries `detailReason` (MOR-6256); every other frame carries
the category, never the detail reason. This is an additive field; the
schema version remains 1.

When the refusal is one direction's own (MOR-6241), `detail` also carries
`missingDirection`, `"rx"` or `"tx"`: the direction whose device is missing. It
is present for `no_rx_device`, `no_tx_device`, `override_not_found`,
`topology_mismatch`, and for `card_held_not_listed` only when the refusal it
replaced carried one; it is absent for every other
reason. It names no device. Receive and transmit select
their device each on its own: a receive start asks only for a capture device, a
transmit start only for a playback device, and each is refused with its own
reason when that device is missing while the other direction keeps running
(`src/rigplane/audio/usb_driver.py: _select_usb_audio_devices`).

On `device_in_use` only, `detail` also says what the refusal saw (MOR-5628):

```json
{
  "reason": "device_in_use",
  "holder": "rigplane-pro.exe",
  "detail": {
    "reason": "device_in_use",
    "candidates": null,
    "endpoint": {
      "name": "Microphone (USB Audio CODEC)",
      "portAudioIndex": 19
    },
    "mode": {
      "requested": "exclusive-preferred",
      "failed": "shared"
    },
    "osError": {
      "code": -9996,
      "text": "Error opening InputStream: Invalid device [PaErrorCode -9996]"
    },
    "holderInfo": {
      "holderClass": "rigplane",
      "exe": "rigplane-pro.exe",
      "pid": 3100
    }
  }
}
```

`endpoint` is the PortAudio device that was opened and its index. `mode.requested`
is the configured capture mode; `mode.failed` is the mode of the open refused
last (`exclusive-preferred` tries exclusive first, then shared). `osError` is the
raw error of that refusal — a PaErrorCode, or the host API's own code (a WASAPI
HRESULT) with its text, as PortAudio gave it — and is omitted when no code said
"in use": Core never invents one. `holderInfo.holderClass` is `self` (this Core
process), `rigplane` (another RigPlane process: a stale Core or a second Pro),
`other` (another program) or `unknown` (the lookup failed, is not available on
this OS, or found no active session; it is never guessed); keep a value you do
not know. `holderInfo.exe` is the holder's executable file name and
`holderInfo.pid` its process id, present only when a session was resolved — never
a path, never a user name. `holder` keeps its meaning: the same file name, for
receivers that read only it. The held-card refusal
(`card_held_not_listed`, MOR-6256) is the one `device_in_use` without any of
this: the card was never opened, so there is no `endpoint`, no `mode`, no
`osError` and no `holder` — Core knows neither the device nor the program.

Unlike the rest of `detail`, this local API (Core to the Pro app) carries the
endpoint's name and index on purpose: the Pro app shows the name to the user,
and the raw refusal with the holder's class is what tells a foreign program from
a stale RigPlane process in a support event. `endpoint.name` is the label
PortAudio supplies for the device, and it can contain text the operator entered
(a Windows input renamed to `Alice's radio mic`, for example). `osError.text` is
the error text as reported. Pro forwards the endpoint name, the mode, the raw
error code, the holder class and the holder's executable name to Sentry.
`holderInfo.pid` is diagnostic: Core exposes it through the status API
(`GET /api/v1/info`) and the public state stream under the listener's existing
access rules, so any client that can reach the listener can read it. Pro never
forwards it to Sentry (adviser decision on MOR-5628). The `/api/v1/audio`
error frame does not change. This is additive; the schema version remains 1
(`src/rigplane/audio/backend.py: AudioBusyFacts`,
`src/rigplane/audio/_usb_holder.py: pick_holder`,
`src/rigplane/web/handlers/audio.py: audio_busy_facts_record`).

```json
{
  "server": "rigplane",
  "version": "3.0.1",
  "proto": 1,
  "radio": "IC-7300",
  "model": "IC-7300",
  "capabilities": {
    "hasSpectrum": true,
    "hasAudio": true,
    "hasTx": true,
    "hasDualReceiver": false,
    "hasTuner": true,
    "hasCw": true,
    "cwText": { "supported": true, "maxLength": 512, "memoryChannel": null },
    "maxReceivers": 1,
    "modes": ["USB", "LSB", "CW", "CW-R", "AM", "FM", "RTTY", "RTTY-R"],
    "filters": ["FIL1", "FIL2", "FIL3"],
    "vfoScheme": "ab",
    "vfoSelect": true,
    "hasLan": false,
    "hasWebrtc": false
  },
  "connection": {
    "rigConnected": true,
    "radioReady": true,
    "controlConnected": true,
    "session": { "busy": false, "retryInSeconds": null, "operatorStop": null },
    "wsClients": 2
  }
}
```

`connection.session` is always present: it reports a start-up busy hold
(`busy` with the hold's retry number in `retryInSeconds` — the live
cooldown remainder while a re-login waits, else the hold's cooldown
between attempts) and reads `busy` false with `retryInSeconds` null
otherwise (pinned by
`test_web_serves_session_busy_during_startup_busy_hold` and
`test_granted_busy_hold_becomes_ready_and_marks_transport_once`).

`connection.session.operatorStop` reports an operator's stop of the radio
connection, the same to every client (pinned by `tests/test_operator_stop.py`):

| Value | Meaning |
|---|---|
| `null` | No operator stop is in force. |
| `"stopped"` | `POST /api/v1/radio/disconnect` ended the connection and its retries; the server does not connect by itself. |
| `"connecting"` | `POST /api/v1/radio/connect` was sent after a stop and that connect is running. |
| `"still_busy"` | The radio refused that connect as busy; the server is stopped again. |

A connect after a stop that fails for another reason returns to `"stopped"`.
Servers older than this field omit it.

## `GET /api/v1/state`

Canonical full state payload for web consumers (camelCase keys).

- Includes `revision`, `healthRevision`, and `updatedAt`.
- Includes `connection` object (`rigConnected`, `radioReady`, `controlConnected`).
- Includes `radioHealth`, a classified server/radio health contract.
- For single-receiver profiles, `sub` key is omitted.
- Supports `ETag` based on `revision` and `healthRevision` for conditional
  requests, so radio-health-only changes are not hidden behind `304 Not Modified`.
- State keys are always present. A field whose observation has not arrived —
  unsupported by the radio, or simply not read yet — publishes `null`, never a
  fabricated default; `txTarget` excepted: it encodes absence fail-closed
  in-band (an unknown-status object), not as a dataclass default. `fieldStatus`
  keeps the reason (`missing`, `undeclared` or `unavailable`) per public leaf
  path (for example `main.freqHz`). Once a value has been observed it stays
  published, even when it later goes stale
  (`runtime_helpers.py: _null_unobserved_public_leaves`).

```json
{
  "main": { "freqHz": 14074000, "mode": "USB", "filter": 1 },
  "revision": 42,
  "healthRevision": 7,
  "updatedAt": "2026-03-15T10:00:00+00:00",
  "radioDetail": { "status": "connected" },
  "radioHealth": {
    "serverReachable": true,
    "radioLink": "connected",
    "readiness": "ready",
    "likelyCause": "unknown",
    "sinceMs": 0,
    "lastError": null
  },
  "wsClients": { "scope": 1, "control": 1, "audio": 0 },
  "sdr": {
    "state": "disabled",
    "device": "",
    "sampleRateHz": 0,
    "spanHz": 0,
    "txFrozen": false,
    "overflowCount": 0,
    "overflowPerMin": 0,
    "reasonCode": null,
    "lastError": null
  },
  "connection": {
    "rigConnected": true,
    "radioReady": true,
    "controlConnected": true
  }
}
```

The server-injected `sdr.reasonCode` is null without a retained failure, otherwise
one of `binding_missing`, `native_loader_failed`, `module_missing`,
`vendor_api_missing`, `vendor_api_unavailable`, `remote_connection_refused`,
`no_device`, `device_busy`, `invalid_setting`, `stream_stalled`, or `unknown`
(`src/rigplane/sdr/types.py: IqFailureReason`,
`src/rigplane/web/server.py: WebServer._sdr_status_payload`). Receivers tolerate
an absent field from older servers and unfamiliar strings from newer servers.
`sdr.lastError` carries the diagnostic text. An `invalid_setting` error can
mean the configured antenna name was absent from the device's RX antenna list.

`sdr.usableBandwidthHz` is the RX IF bandwidth read back from the IQ device
after applying its sample rate. `sdr.levels.gains` reports named gain elements
as returned by the driver. `sdr.levels.clipPct` is the percentage of IQ samples
whose absolute I or Q component reached 0.98. `sdr.levels.rmsDbfs` is the RMS
of the complex samples in dBFS, with a floor of −160 dBFS. The server samples
the readout once per second using blocks received in the preceding second.
Bandwidth and levels may be absent when no measurement is available, and
`levels` may be null.

When the scope-health monitor has a verdict, `radioHealth.scopeHidden` reports
whether the panorama is hidden. When present, `radioHealth.scopeHiddenCause`
is `scope_off` (panel scope off), `output_off` (waveform output off), `silent`
(scope frames stopped), `scope_paused` (the panel scope went off after streaming
with it on), or `null` when there is no cause.

`radioHealth.scopeFlagReadback` carries the latest successful live read during
scope silence, with boolean `scopeOn` and `outputOn` from CI-V 0x27 0x10 and
0x27 0x11 respectively. It is absent until a read succeeds and removed when
frames resume. Adding, changing, or removing it advances `healthRevision`
while preserving the age of the classified health state. Receivers tolerate
absent fields and unrecognized cause values.

`radioHealth.reconnectAttempts` (MOR-5664) is what each reopen of a serial
link observed, oldest first. It is absent until the link has reopened once
(a LAN radio never has it). Both serial links (Yaesu CAT and Icom CI-V)
record every port open after their first successful one, including opens
made while the port is missing; the first connect and discovery or probe
opens are not recorded. Each entry carries `attempt` (1-based over the
link's lifetime), `atMs` (epoch milliseconds), `device` (the device path
tried), `open` (`opened` or the closed class token of a failed open:
`serial_not_found`, `serial_permission_denied`, `serial_busy`,
`serial_timeout`, `serial_unknown`; receivers tolerate values a newer Core
adds) and, on a failed open that raised an OS error, `osError` (`kind`,
`code`, `name`). At most the last 32 attempts are kept. A new entry bumps
`healthRevision` and reaches the control WebSocket with the next state
update; it does not reset `radioHealth.sinceMs`, which changes only when
the classified health facts change.

`radioHealth.likelyCause` distinguishes these public states:

| Value | Meaning |
|---|---|
| `server_unreachable` | Browser/client cannot reach the web or proxy server. The server normally cannot emit this for itself; clients derive it from HTTP/WS failures. |
| `radio_network_lost` | Server is reachable, but the radio link is disconnected or reconnecting. |
| `radio_remote_control_unreachable` | Server is reachable and the radio host answers, but its remote-control server is not listening; the link is disconnected or reconnecting. |
| `radio_not_responding` | Radio link still exists, but CI-V/control data is delayed or stalled. |
| `radio_powered_off_likely` | Server is reachable and either the radio was previously available and repeated timeout/recovery evidence suggests it is off or unreachable, or the server started against a radio that has not answered at all, or the link is open and the radio refuses every request (CI-V `FA`, CAT `?;`) without answering one (`src/rigplane/core/serial_health.py: SerialLinkHealth.record_refusal`). |
| `radio_not_connected` | Server is reachable. It started while the radio's serial port could not be opened, the latest attempt to open the port failed, and the radio has not answered since. |
| `radio_session_busy` | The radio's LAN session is held by another client during a start-up busy hold; the first connect keeps retrying. |
| `operator_disconnected` | The operator disconnected the radio on purpose; health readiness is `idle`, which appears only with this cause (`src/rigplane/web/runtime_helpers.py: classify_radio_health`). |
| `unknown` | Insufficient evidence or healthy/ready state. |

## `GET /api/v1/capabilities`

Profile-backed capabilities used to build dynamic UI.

Notable fields:

| Field | Type | Notes |
|------|------|-------|
| `receivers` | `int` | Receiver count of the state the server serves: from the active profile. For a provider-owned backend (an external rigctld) it is the provider's own — `2` when it reports `dual_rx`, else `1` — whatever model is configured |
| `modeFamilies` | `object` | Profile `[modes] families`: family name -> mode names, e.g. `{"cw": ["CW-U", "CW-L"]}`. `{}` when the profile declares none. Also in `/api/v1/info` `capabilities`. Use it instead of guessing a radio's CW mode names. |
| `computerVoiceNeedsData` | `true` (optional) | This control link puts the computer's voice on the air only with DATA on (`[data_mode].computer_voice_by_transport`; the Xiegu G7250 over USB). RigPlane turns DATA on before a key that carries the sound and puts it back after the release. A client that sends its own sound waits for `audio_tx_format` before it keys, so the key is known to carry it. Absent on every other radio and link, and on older servers |
| `vfoScheme` | `"ab"` \| `"main_sub"` \| `"ab_shared"` \| `"single"` | VFO label scheme of the state: from the active profile. For a provider-owned backend it is the shape of the state the provider reports (`single` for an external rigctld: one receiver-level readout), also when the configured model resolves to a profile (`--model FT-991A`): the profile then lends its catalogs only, and `vfoReadback` is absent. The A/B selection the daemon still accepts is a separate fact: the `vfo` entry of `capabilities` (present exactly when the daemon answered its VFO and accepts `set_vfo`); a `single` readout with that entry keeps the A/B selector, one without it has none |
| `vfoSelect` | `bool` (optional) | Whether the radio can be told to use VFO A or VFO B (`set_vfo` with `A`/`B`): `false` when it has no such command (the FT-991A can only exchange the two) or has one VFO per receiver. The server admits that command by the same rule. For a provider-owned backend it says whether the provider accepts the selection. Absent on older servers and when no profile is resolved; a client then decides from `vfoScheme` and the `vfo` entry of `capabilities`. Also in `/api/v1/info` `capabilities`. Not the `vfoSelect` reading of the radio state |
| `powerOnByCommand` | `"from_standby"` \| `"unsupported"` | **Added in 3.6.0 (not yet released)** — absent from v3.5.1 (which has only the separate `powerOnCommand` field saying the profile binds a power-on command, not that it brings a powered-off radio back). Whether a power-on command turns the radio back on over the active connection's transport (profile `[power].power_on_by_command`; `unsupported` for a rigctld or unknown backend). `from_standby`: it does, but only from standby: the radio must still be powered and its control link (USB serial port, LAN server) still up after power-off; on radios with a "Power OFF Setting (for Remote Control)" menu (IC-7610, IC-9700) power-on by command, over USB as well as LAN, also needs that menu set to Standby. `unsupported`: the radio cannot be turned back on by command reliably, or it is not proven (IC-7300 over USB: two bench power cycles passed, but after a later power-off Windows lost USB enumeration of the radio until the cable was replugged). The `from_standby` values (IC-7610, IC-905, IC-9700) are from Icom documentation, not bench-proven. More values may be added: a client must treat a value it does not know as `unsupported` and must not fail on it |
| `powerOnByCommandByTransport` | `{"serial": string, "lan": string}` | **Added in 3.6.0 (not yet released)** — absent from v3.5.1. The same value for each transport (`unsupported` for a transport the radio does not have), so a client can tell what another connection would allow. Same values and the same rule for unknown values as `powerOnByCommand` |
| `unappliedWrites` | `{command_name: reason}` | Optional map of write command names to human-readable reasons, for the active control transport. Entries identify writes known not to apply; reads remain independent. Absence of an entry does not prove a write works. Clients must tolerate unknown fields and command names. |
| `vfoEqualizeDirection` | `"selected_to_other"` \| `"a_to_b"` \| `"main_to_sub"` (optional) | Which side `vfo_equalize` overwrites: the other VFO takes the selected one (CI-V single receiver), VFO B takes A (Yaesu CAT single receiver), or SUB takes MAIN (dual receiver). Present only when the active profile backs `vfo_equalize`; absent for a provider-owned state. Receivers treat an unknown value as "direction not known". |
| `frontPanelVfoChangeUnreported` | `true` (optional) | **Added in 3.6.10 (not yet released)**. Present, and `true`, only when the active profile declares `[vfo].front_panel_vfo_change_by_transport` `"unreported"` for the active control transport (the Xiegu G7250 over LAN): a VFO change made on the radio's own front panel does not reach Core over that link, so the served VFO readings can be those of a VFO the radio has since left. Absent when the profile claims nothing for the link, which does not mean the radio reports it. |
| `freqRanges[].bands[].bsrCode` | `int` (optional) | Band Stack Register code for `set_band` |
| `maxPowerW` | `int` (optional) | The profile's flat rated maximum TX power in watts (`[power].max_watts`): the base the per-band `txBands[].maxPowerW` rows are compared with. Absent when the profile declares none. Also in `/api/v1/info` `capabilities` |
| `txBands[].maxPowerW` | `int` (optional) | Rated maximum TX power of that band in watts (profile band row `max_power_w`), never above `maxPowerW`. The RF power slider follows the band the active receiver is on, by `powerUnit`: `raw_255` keeps the full range and labels the level in watts (level x band maximum); `watts` scales the range to the band maximum over the flat `maxPowerW`. Full range and a percent label when no band declares a maximum, `powerUnit` is absent or the frequency is unknown. It is display data only: a power value that is sent is never clamped or rescaled by it |
| `powerUnit` | `"raw_255"` \| `"watts"` (optional) | How the radio's `powerLevel` is scaled: the attached radio's `native_power_unit`. `raw_255` (Icom): a percentage of the current band's rated maximum. `watts` (Yaesu CAT): a fraction of the flat `maxPowerW`. Present with `maxPowerW`; absent when the radio does not declare it. Also in `/api/v1/info` `capabilities` |
| `memory` | object (optional) | The profile's `[memory]` section: how stored memory channels are addressed. `addressing` is `"channel"` (one numbered list), `"group_channel"` or `"band_channel"`; `firstGroup`/`lastGroup` and `firstChannel`/`lastChannel` are the inclusive bounds; `recall` says `set_memory_mode` with `{channel, group}` (`group` within `firstGroup`..`lastGroup`, the first group on a `channel` list) recalls that channel; `{channel}` alone is the older form and is not a recall on every radio. Present only when the active profile declares the section; absent otherwise, with no resolved profile and on older servers. Also in `/api/v1/info` `capabilities`. A client steps memory channels only inside these bounds and treats an absent `memory` as "cannot step memory channels" |
| `scopeSource` | `null` | Legacy field, currently always null; select the source per scope subscription with `sourceId` |
| `scopeDefaultSourceId` | `"radio"` \| `"audio_fft"` \| `"iq_fft"` \| `null` | Configured default, separate from discovery in `scopeSources`. CLI/config `hardware` maps to `radio`, `sdr` to `iq_fft`; `audio_fft` is unchanged. `auto` chooses the first discoverable ID in order `iq_fft`, `radio`, `audio_fft`, or null when none exist. See `src/rigplane/web/server.py: WebServer._scope_source_capabilities` |
| `scopeSources` | `string[]` | Discoverable IDs (`radio`, `audio_fft`, `iq_fft`) from source capability/configuration. Audio FFT still requires observed RF mapping facts; discovery does not grant a view or establish live coverage. See `src/rigplane/web/server.py: WebServer._serve_capabilities` |
| `scopeConfig.defaultSpan` | `int` | Legacy UI hint, currently 500000 Hz; the subscription's granted `view` defines its negotiated geometry |
| `audioConfig` | object | Web audio transport defaults |
| `webrtc.available` | `bool` | Whether the optional `rigplane[webrtc]` backend is importable; this does not indicate that the default-off `WebConfig.webrtc_enabled` transport gate is enabled |
| `capabilities` contains `select_tuning_source` | tag | Present exactly when the attached radio admits `select_tuning_source`, the command behind `set_memory_mode` with `source` (`src/rigplane/web/runtime_helpers.py: projected_tuning_source_tag`): the FTX-1 and every CI-V profile that declares the 07/08 pair (IC-705, IC-7300, IC-7300MK2, IC-7610, IC-905, IC-9700). Absent for the X6100, X6200, G7250, TX-500 and FT-991A, and for an external rigctld. A client offers its VFO/memory switch only with this tag. The same answer is in `/api/v1/info` `capabilities.tags` and in the `capabilities` list of the WebSocket hello |

| `cwText` | object | Whether `send_cw_text` works on this radio; see below. Required whenever a profile is resolved |

### `cwText`

`cwText` says whether typed CW text can be sent, from the
profile's `[cw_text]` section. It is inside `capabilities` on
`/api/v1/info` (next to `hasCw`) and a top-level key on
`/api/v1/capabilities`; both carry the same three fields. It is absent only
when no profile is resolved (a provider-owned backend).

| Field | Type | Notes |
|------|------|-------|
| `supported` | `bool` | `false`: `send_cw_text` is refused |
| `maxLength` | `int` | Longest text one request may carry; longer text is refused, never truncated or split |
| `memoryChannel` | `int` \| `null` | Keyer memory channel the text is written to and played from (FTX-1: KM then KY); `null` when the radio sends text directly (Icom) |

`cwText.supported` is true only when the profile enables CW text and the
active backend can send it: an external-rigctld backend publishes `false`
even with an IC-7300 profile (the limits still come from the profile), the
same check that makes it refuse the send.

`cwText` is separate from the `cw` tag and `hasCw`, which keep driving the
CW decoder, console and keyer controls: the FTX-1 publishes `hasCw: true`
and `cwText.supported: false`. The `cw` tag does not gate sending: a radio
with `cwText.supported: true` sends (and `POST /api/v1/radio/cw/stop`
stops) without it. The server enforces both facts in one place
(the radio's `send_cw_text`), so `POST /api/v1/radio/cw/send`, the
WebSocket `send_cw_text` command and the CLI `cw` command refuse the same
requests with the same message:

| Refusal | Message | HTTP | WebSocket | CLI |
|------|------|------|------|------|
| Text too long | `CW text too long for <model>: got <n> characters, limit is <maxLength>` | `400` `invalid_request` | `command_failed` | `Error: <message>`, exit 1 |
| Not supported | `<model> does not support sending CW text yet` | `409` `unsupported_command` | `unsupported_command` | `Error: <message>`, exit 1 |
| Backend cannot send CW text (external rigctld) | `radio does not support this command` | `409` `unsupported_command` | `unsupported_command` | `Error: <message>`, exit 1 |
| Ended by a CW stop before it was sent (Yaesu CAT only) | `CW text send to <model> was cancelled by a CW stop` | `409` `command_cancelled` | `command_cancelled` | `Error: <message>`, exit 1 |
| Ended by a transmit abort before it was sent | `CW text send to <model> was cancelled by a transmit abort` | `409` `command_cancelled` | `command_cancelled` | not reached (see below) |
| Read-only mode enabled | `read-only mode: send_cw_text rejected` | `403` `read_only` | `command_failed` | `Error: <message>`, exit 1 |
| Controller / TX authority refusal (remote-only session, another TX owner, radio already transmitting, controller not ready) | `<refusal code>` (`controller_tx_unsupported`, `radio_tx_unowned`, `controller_busy`, `controller_not_ready`, ...) | refusal's own status (`403`, `409`, `503`) `<refusal code>` | `command_failed` | not reached |
| Unexpected failure | `<reason>` (radio-control HTTP responses redact credentials/tokens; file paths are shown as-is) | `500` `command_failed` | `command_failed` | `Error: <message>`, exit 1 |

Clients only display these values.

The last two rows are sends that were accepted but still pending when a
stop or a transmit abort arrived; the HTTP rows apply to
`POST /api/v1/radio/cw/send` and to `send_cw_text` on
`POST /api/v1/commands` (there in its `ok: false` envelope, with the raw
reason text: the generic commands path does not redact).

- CW stop (`POST /api/v1/radio/cw/stop`, WebSocket `stop_cw_text`): on a
  Yaesu CAT radio it ends every send admitted before it, including one
  waiting behind another send; none of them writes its keyer memory or
  plays it after the stop. On a CI-V radio the stop is sent at once but
  does not end a multi-frame send in progress: its remaining frames are
  still sent and it answers success.
- Transmit abort (the managed TX abort fence going stale: `force_off` on
  `POST /api/v1/managed-transmit/command`, the radio transport going away,
  or shutdown): on both backends no frame or write of the send follows the
  abort; what the radio already received stays sent.

The CLI `cw` command runs without the managed TX composition, so no abort
reaches it. A request whose own connection or server task is cancelled
(shutdown, client gone) still ends without a response.

Audio FFT is selected explicitly with `sourceId: "audio_fft"` on
`/api/v1/scope`; it no longer has a separate endpoint. See
[Scope subscriptions](scope.md#websocket-subscriptions) for negotiation and the
v2 binary format.

---

## WebSocket And DataChannel Endpoints

| Path | Direction | Payload |
|------|-----------|---------|
| `/api/v1/ws` | bi-directional | JSON commands/events/state updates |
| `/api/v1/scope` | bi-directional | JSON subscribe/unsubscribe/pong client frames, binary scope frames from the server |
| `/api/v1/audio` | bi-directional | JSON control + binary audio frames |
| `/api/v1/rigctl` | bi-directional | rigctld command lines as text messages in, one text reply per command; session-scoped, see [rigctl channel](#rigctl-channel-apiv1rigctl) |

All four are WebSocket upgrades behind the same Host and Origin guards
described under [Host allowlist, Origin guards](#host-allowlist-origin-guards). The optional
gated WebRTC transport uses `control`, `scope`, and `audio` DataChannels
that mirror the first three routes, plus its own `rigctl` channel with a
versioned CAT attach. WebRTC changes only the transport, not command
names, event names, or binary headers.

Binary audio frames use an 8-byte header followed by codec-specific payload:

| Offset | Size | Field | Notes |
|--------|------|-------|-------|
| `0` | 1 | `msg_type` | `0x10` RX, `0x11` TX |
| `1` | 1 | `codec` | `0x01` Opus, `0x02` PCM16 |
| `2` | 2 | `sequence` | uint16 little-endian |
| `4` | 2 | `sample_rate` | encoded as Hz / 100, uint16 little-endian |
| `6` | 1 | `channels` | `1` mono, `2` stereo |
| `7` | 1 | `frame_ms` | advisory frame-duration label |
| `8..` | variable | payload | codec-specific audio bytes |

`frame_ms` is advisory. Consumers must derive actual audio length from the
payload and metadata, not from a fixed frame-duration assumption. For PCM16,
use `payload_bytes / (channels * 2)` to compute sample frames and use the
header sample rate for playback timing; Opus consumers should decode the
payload and use decoder output metadata.

A `0x11` TX frame reaches the radio while the managed TX intent is keyed or a
fresh PTT readback reports TX, whoever keyed the radio (`runtime/tx_gate.py:
tx_gate_open`). Any other TX `msg_type`, including the retired `0x12`, is
dropped as a wrong type (fail-closed).

An `audio_start` with `direction: "rx"` whose stream fails to start is answered
on `/api/v1/audio` with `{"type": "error", "message": ..., "reason": ...}`:
`message` keeps the fixed prefix `audio_start: RX audio failed to start:` and
appends only the failure category, and `reason` carries the same category
(`src/rigplane/web/handlers/audio.py: AudioBroadcaster._notify_relay_start_failure`).
The category is one of the publishable `AudioStartFailureReason` values
(`usb_topology_names`, `usb_topology_unavailable`, `usb_ambiguous`,
`open_timeout`, `device_in_use`, `device_access_denied`, `format`,
`radio_not_connected`, `other`)
classified by `src/rigplane/audio/usb_driver.py: audio_start_failure_reason`.
`device_access_denied` means Windows refused the device open with
E_ACCESSDENIED (0x80070005): another program is using the radio's audio
device, or Windows privacy settings block access to it. It is decided by
the refusal code, never by message text, and carries no `holder`.
Receivers must tolerate unknown categories with the generic failure handling.
`radio_not_connected` replaces `other` when Core already knows the control
link is not connected/answering (the connect-time identity hold owns the
radio — e.g. a powered-off rig whose serial port is open but whose identity
read never answered); it is assigned by the shared RX admission
(`AudioBroadcaster._start_relay`), never per radio. Receivers must tolerate
unknown categories with the generic failure handling. Exception text
is never sent, so the frame is safe to show a remote client (the one deliberate detail is `holder`, the executable file name of the program holding the radio's audio input, present only with `device_in_use` and only when it could be found); a `device_in_use` frame
whose cause says more than the category also carries `detailReason`
(`card_held_not_listed` when the radio's sound card is held on Linux and was
never listed, MOR-6256) — additive, older clients ignore it, and a plain
in-use frame carries no such key; the same category
appears under `audioReceive.failure.reason` in `GET /api/v1/info`.

An `audio_start` with `direction: "tx"` that the device selection refuses for
the transmit direction alone — the station computer lists no playback device
for the radio (MOR-6241) — is answered on the same open socket with
`{"type": "error", "message": "audio_start: TX audio failed to start: <category>", "reason": <detail reason>}`:
`message` carries the publishable category (`other` for a missing device,
`device_in_use` when the card is held, `usb_topology_unavailable` when
several are listed and none can be chosen)
and `reason` the typed detail reason behind it (`no_tx_device`,
`override_not_found`, `topology_mismatch`, `unavailable`,
`card_held_not_listed`), never exception
text or a device name. It is decided by the refusal's type, not by text.
The socket stays open and this client's receive goes on; the client ends
only the transmit attempt. Every other transmit start failure keeps its
earlier handling (the socket closes).

An `audio_start` with `direction: "tx"` may carry `source: "microphone"`
(MOR-7091): the page's microphone stream. It feeds the radio only while
the station itself holds a transmission no CAT channel started; receive
never feeds, and an observed ON without an intent never opens it. Dropped
frames die in the audio path and in the push submission guard, with a
throttled log line only under a CAT transmission.
Absent or any other value keeps the legacy stream, which serves whatever
transmission is keyed while it is armed. Local and remote tickets follow
the same rule.

### `/api/v1/ws` command envelope

```json
{"type":"cmd","id":"42","name":"set_freq","params":{"freq":14074000,"receiver":0}}
```

Response:

```json
{"type":"response","id":"42","ok":true,"result":{"freq":14074000,"receiver":0}}
```

Error response:

```json
{"type":"response","id":"42","ok":false,"error":"command_failed","message":"..."}
```

`set_memory_mode` with `source` is the radio's VFO/memory switch:
`{"source":"vfo"}` or `{"source":"memory"}`, alone — together with `channel`,
`group` or `recall` the request is refused. It is never coalesced, and its
response frame carries the radio's outcome (`ok: false` with
`radio_nak`, `command_timeout` or `unsupported_command`) instead of
acknowledging an enqueue. The control WebSocket flushes pending memory
selections before enqueuing the switch. The channel selection form requires
`channel` and accepts optional `group` and `recall`.
See `docs/api/command-catalog.md`.

High-frequency `set_*` commands (same command name and receiver — and, for
`set_filter`, `set_vfo`, `select_vfo` and `set_band`, the same target — on one
session, arriving faster than one per 50ms; `set_vfo_freq` is exempt) are coalesced with last-value-wins semantics
instead of being dropped. Only one physical enqueue happens per
50ms pacing window: the newest frame in the window always survives to that
enqueue, and any frame it replaces before flush is ACKed immediately with an
honest supersede reply instead of a real result:

```json
{"type":"response","id":"41","ok":true,"result":{"superseded":true}}
```

The frame that is actually enqueued at the pacing boundary — always the most
recent one received, never an older one — gets the normal enqueue ACK, exactly
like a command that was never rate-limited:

```json
{"type":"response","id":"42","ok":true,"result":{"freq":14074000,"receiver":0}}
```

For queued (legacy and coalesced) commands such as `set_freq`, the
`response` frame acknowledges enqueue only, never the outcome: a command
the radio later refuses still answers `ok: true` here. The outcome arrives as
a `command_lifecycle` frame correlated by `commandId` — `failed` when the
radio NAKs the write — delivered to clients subscribed to the `events` (or
`state`) stream:

```json
{"type":"command_lifecycle","commandId":"42","state":"failed","message":"..."}
```

A queued write a newer queued write for the same receiver replaces before it
reaches the radio ends the same way, with state `superseded`.

### State update stream (`/api/v1/ws`)

Server publishes `state_update` messages in two shapes:

- Full snapshot:
  ```json
  {"type":"state_update","data":{"type":"full","data":{...},"revision":1}}
  ```
- Delta update:
  ```json
  {"type":"state_update","data":{"type":"delta","changed":{"main":{"freqHz":14075000}},"revision":2}}
  ```

### Managed-transmit refusals

`POST /api/v1/managed-transmit/command` keeps its admission fields and adds a
typed `code` on rejected admissions (`409`):

```json
{"ok":false,"operation":"transmit_on","result":"rejected","code":"tx_held_by_other"}
```

Managed PTT commands (`ptt`, `ptt_on`, `ptt_off`) on the control WebSocket
add the same `code` to their existing failure response. Existing `error` and
`message` fields remain, including `radio_nak` for a rejected PTT admission:

```json
{"type":"response","id":"42","ok":false,"error":"radio_nak","message":"another client is transmitting","code":"tx_held_by_other"}
```

The closed producer vocabulary is
`runtime/managed_tx_state.py: ManagedTxRefusalReason`. The SDK body record is
`web/api_contract.py: ManagedTransmitCommandReply`.

| Code | Meaning |
|------|---------|
| `tx_held_by_other` | The refused admission identifies another TX holder. |
| `release_in_progress` | Kept for older servers; not sent since 3.6.9 (MOR-6189). |
| `authority_unavailable` | Managed transmit authority is unavailable. |
| `read_only` | The server is in read-only mode. |
| `controller_refused` | Controller currency or remote-mode policy refused the request. |
| `radio_refused` | Reserved for a radio refusal; an admission rejection alone does not establish this reason. |
| `other` | The refusal has no more specific reason. |

HTTP permission/unavailable responses also add `code` while retaining their
existing status and fields: read-only remains `403` with `error: "read_only"`,
controller refusals retain `controller_*` in `error`, and missing authority
remains `503` with `error: "managed_tx_unavailable"`. An existing
`radio_tx_unowned` refusal uses `other`; it is not a radio NAK.

Receivers must tolerate unknown codes, show a generic refusal, and retain the
original code for support reports. The frontend maps known codes to localized
toasts and keeps the raw code in browser diagnostics. Older responses without
`code` remain valid. Accepted command replies keep their existing shape.

The shared golden `tests/fixtures/managed-tx-refusal-wire.json` is replayed by
`tests/test_managed_tx_refusal_contract.py` through the HTTP/WS handlers and by
`frontend/src/lib/transport/__tests__/managed-tx-refusal.isolated.test.ts`
through the browser WS consumer.

### Managed-transmit notices

`managedTransmit.notice` carries notice-only codes, never a failed state: the
key went out (or the release ended) and the operator is told what the radio
answered. A notice survives the release that follows and the next accepted key
clears it; it never refuses, unkeys or blocks anything.

| Code | Meaning |
|------|---------|
| `radio_not_transmitting` | An accepted key the readback kept reporting receive for (MOR-5433). |
| `tx_state_unknown` | An accepted key with an unreadable TX state (MOR-5433 round 2). |
| `release_unconfirmed` | An owed release whose repeats ended unconfirmed (MOR-6189). |
| `computer_sound_needs_data_on` | An accepted key whose DATA switch for the computer's sound failed (MOR-4822). |

The vocabulary is `runtime/managed_tx_state.py: NOTICE_LAST_ERRORS`. The SDK body
record is `web/api_contract.py: ManagedTransmitBlockRecord`. Receivers must
tolerate unknown codes, show a generic notice and retain the original code for
support reports.

### Pushed fact records (`/api/v1/ws`, MOR-4279)

Three fact groups that `GET /api/v1/managed-transmit` and `GET /api/v1/info`
serve over HTTP are also pushed to control-WS clients, as typed records from
the same producers the endpoints use. Every push is change-driven: nothing is
sent per frame or on a timer while the facts are unchanged, and a client that
connects receives the current values in its connect-time snapshot (the state
baseline and one `managed_transmit_changed` event). The pydantic-free record
types live in `rigplane.web.api_contract` (`ManagedTransmitDocument`,
`ConnectionIdentityRecord`, `ConnectionSessionRecord`, `AudioReceiveRecord`);
`rigplane.web.state_schema` pins the same shapes for the conformance tests.

- The `managed_transmit_changed` event carries the full managed-transmit
  document as its `data` — the same record `GET /api/v1/managed-transmit`
  returns, including `txObservation.observedPtt`:
  ```json
  {"type":"event","name":"managed_transmit_changed","data":{
    "schemaVersion":1,"sampledAt":"2026-11-08T12:00:00.000Z",
    "managedTransmit":{"status":"available","intent":{"kind":"ptt","owner":"…"},
      "releaseRequired":false,"lastError":null,"lastActuation":null,
      "abortErrors":[],"tot":{"configuredSeconds":180.0,"active":false,
      "remainingMs":null,"expiresAt":null}},
    "txObservation":{"observedPtt":"off"}}}
  ```
  Clients that treated the event as a bare invalidation signal (`data` was
  `{}` before MOR-4279) keep working: the extra fields are additive. The
  event is coalesced: only the latest queued document is delivered per
  change burst.
- The public state payload's `connection` object carries `identity` and
  `session` — the same records `GET /api/v1/info` serves in its
  `connection` block (`web/server.py: WebServer._connection_identity_payload`
  and `_startup_busy_session_payload`). They arrive in the connect-time
  full state and in `state_update` deltas whenever they change; on payloads
  built without a web server both leaves are `null`/absent.
- The public state payload carries `audioReceive` — the same record as the
  `audioReceive` object of `GET /api/v1/info`
  (`web/handlers/audio.py: AudioBroadcaster.rx_start_status`): schema
  version 1 with the latest RX-start `failure`, or `null`.
- The public state payload carries `digitalVoice` — the same record as the
  `digitalVoice` object of `GET /api/v1/info`
  (`web/server.py: WebServer._digital_voice_payload`): `enabled`/`receiver`
  say whether the FreeDV station decoder is switched on and for which
  receiver; `sync`, `snr_db`, `tune_hint` and `overloaded` are its live
  status (the off-state record — no sync, no SNR, no hint, not overloaded —
  while switched off). The `set_digital_voice` command (`enabled: bool`,
  `receiver?: int=0`) switches it; it never touches the radio — set the
  receiver to USB with the ordinary `set_mode` command first. A failing
  decoder switches it back off with a `digitalVoiceSwitchedOff`
  notification. The `digital_voice` capability tag in
  `GET /api/v1/capabilities` says the station offers it (decoder configured
  and PCM RX audio). Refused without a decoder or on Opus-native radios.
  Without a decoder the state and info documents omit the leaf entirely;
  a missing `digitalVoice` reads as off. The panel shows
  "radio is not in USB" from the observed mode instead of the server
  guarding it.
  A listener asks for the decoded speech with `rx_digital_voice: true` on
  its RX `audio_start`:

  ```json
  {"type":"audio_start","direction":"rx","rx_digital_voice":true}
  ```

  The default is `false`, and the flag is strictly opt-in: only a boolean
  `true` requests speech — an unknown or non-boolean value keeps today's
  radio sound, as does `false`. When the station decoder is switched off
  (or the station offers no digital voice at all) a flagged listener also
  keeps today's bytes; nothing is refused and no error is sent. Only
  flagged listeners hear the speech while FreeDV is on; everyone else —
  and the taps — keep the radio audio. When the requested receiver is not
  in the current RX stream the relay keeps the radio sound for that
  listener and the operator gets a `digitalVoiceSwitchedOff` notification
  with reason `receiver_not_in_stream`.

### `set_band` workflow (`/api/v1/ws`)

```json
{"type":"cmd","id":"73","name":"set_band","params":{"band":5}}
```

`band` is BSR code from `freqRanges[].bands[].bsrCode`.
Backend path:

1. Try BSR recall (`0x1A 0x01 <band> 0x01`).
2. If recall fails, fallback to profile `default_hz` for matching `bsr_code`.
3. If profile has no matching `bsr_code`, command is acknowledged but no retune happens.

---

## Operational Runbook

### Power on/off through HTTP

```bash
curl -X POST http://127.0.0.1:8080/api/v1/radio/power \
  -H "Content-Type: application/json" \
  -d '{"state":"on"}'
```

### Audio bridge start/status/stop

```bash
curl -X POST http://127.0.0.1:8080/api/v1/bridge
curl http://127.0.0.1:8080/api/v1/bridge
curl -X DELETE http://127.0.0.1:8080/api/v1/bridge
```

### Change band-plan region

```bash
curl -X POST http://127.0.0.1:8080/api/v1/band-plan/config \
  -H "Content-Type: application/json" \
  -d '{"region":"IARU-R1"}'
```

### Refresh EiBi cache

```bash
curl -X POST http://127.0.0.1:8080/api/v1/eibi/fetch \
  -H "Content-Type: application/json" \
  -d '{"force":true}'
```

## Modules

- `server.py` — asyncio HTTP/WebSocket server and WebSocket channel routing
- `web_routing.py` — HTTP route table (`dispatch_http_request`)
- `handlers/` — control, scope, audio and diagnostics channel handlers (package: `control.py`, `scope.py`, `audio.py`, `diagnostics.py`)
- `radio_poller.py` — state polling and command queue execution
- `runtime_helpers.py` — canonical public state/capability shaping
- `dx_cluster.py` — DX spot ingest and buffering

## See Also

- [Web UI Guide](../guide/web-ui.md)
- [Audio](audio.md)
- [Scope](scope.md)

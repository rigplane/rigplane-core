# Standalone simulator serve contract (MOR-3593)

`python -m rigplane_testkit.sim serve` runs a testkit radio simulator as its
own process with a local HTTP control endpoint. The launcher is dev tooling:
it ships in `rigplane_testkit`, not in the published `rigplane` wheel.

## Command line

`python -m rigplane_testkit.sim serve --radio ic7610 [flags]`

| Flag | Default | Meaning |
| --- | --- | --- |
| `--radio` | (required) | Model to simulate. Choices: `ic7610`, `ic9700`, `ic7300mk2` (Icom LAN), `ic7300`, `ic7110`, `ftx1` (serial). |
| `--seed` | `0` | `FaultPlan(seed=...)` for the simulator; makes fault decisions reproducible. |
| `--bind` | `127.0.0.1` | Simulator bind address. `0.0.0.0` is an explicit opt-in to be reachable from another machine. For `ic7300`: the serial fake's TCP listener bind. |
| `--control` | `127.0.0.1:0` | Control endpoint `HOST:PORT`; IPv6 literals bracketed as `[host]:port` (a bare literal is a CLI error). Port 0 = ephemeral, reported on stdout. |
| `--trace` | off | Append the trace as JSON lines to this file. |
| `--keepalive-hold-s` | `85.0` | Dead-session hold; the recorded real IC-7610 holds 83.4–85.9 s. The simulator's constructor default (0.5 s) is for fast unit tests. |
| `--username` | constructor default | Login username the simulator accepts (otherwise `MockIcomRadio`'s fixed test value). |
| `--password` | constructor default | Login password the simulator accepts. Never printed, logged or returned. |

With `--radio ic7300` or `--radio ftx1` the LAN-only flags
(`--keepalive-hold-s`, `--username`, `--password`) are accepted and
ignored.

## Startup line

Once the simulator and the control endpoint are listening, exactly one JSON
line is printed to stdout (nothing else ever goes there — logs go to stderr),
with this key set and order:

```json
{"sim":"rigplane-sim/1","radio":"IC-7610","fidelity":"A","evidence":"simulated",
 "transport":"lan","host":"127.0.0.1","control_port":12345,
 "username":"...","control":"http://127.0.0.1:12345","seed":0}
```

(`username` from `--username`, else the fixed test value; `control_port` is
the radio LAN port a client connects to; `control` is the HTTP endpoint
below. `radio` is the capability model — `IC-9700`/`IC-7300MK2` personalities
report `fidelity:"C"` instead of `"A"`; see the LAN personalities section.)

## Control endpoint

Local HTTP with JSON bodies (aiohttp; handlers run on the simulator's event
loop — one loop, no threads).

- `GET /state` → `{"frequency_hz":int,"mode":int,"ptt":bool,"session_held":bool,"login_count":int}`
- `GET /trace?since=N` → `{"events":[...],"next":int}` — records with `n >= N`.
- `GET /audio/tx?since=N` → the simulator's TX-audio sink over frames `N..`:
  `{"frames":int,"payload_bytes":int,"ptt_off_frames":int,"inner_seq_gaps":int,
  "first_received_at":float|null,"last_received_at":float|null,
  "sample_rate":int|null,"channels":1,"codec":"pcm16"|null,
  "format":"pcm16"|"non_pcm16"|"unknown"|"mixed"|"default"}` (monotonic-clock
  values of the simulator process; `sample_rate`/`codec` are the TX format the
  sink learned from the client's accepted conninfo — a negotiated 16 kHz
  capture reports 16000, never a profile constant; `"unknown"` = frames with
  no learned format (bare conninfo), `"mixed"` = a format change inside the
  slice (rate/codec null), `"default"` = nothing captured and nothing
  learned (the IC-7610 profile value, which mislabels nothing);
  `inner_seq_gaps` counts sequence discontinuities inside the slice). The
  IC-7610 backend is built with `capture_tx_audio=True` for this.
- `GET /audio/tx.wav?since=N` → the same frames as an `audio/wav` body
  (16-bit PCM, mono) labeled with the learned TX format, or HTTP 409
  `{"ok":false,"outcome":"format_default"|"format_unknown"|"format_mixed"|"format_non_pcm16"}`
  when the capture has no single learned PCM16 format. `"format_default"`
  means the slice has no captured frames and no TX format is currently known.
  Both routes answer HTTP 404 `{"ok":false,"outcome":"unsupported"}` on the serial backends.
- `POST /stop` → `{"ok":true}`, then a clean shutdown (same path as
  SIGINT/SIGTERM); a second `POST /stop` before it completes is harmless.
- `POST /event` with `{"event":"<name>", ...args}` → `{"ok":true,...}`, or
  HTTP 400 `{"ok":false,"error":"unsupported"|"invalid_args",...}` for an
  unknown event / bad arguments.

### Events (all take effect immediately, i.e. `at=0`)

| Event | Arguments | Effect |
| --- | --- | --- |
| `set_frequency` | `hz` (int, 1..9999999999) | `radio.set_frequency(hz)`. |
| `session_drop` | `notice` (bool, default true) | `radio.drop_session(at=0.0, notice=...)`. |
| `power_cycle` | `down_for_s` (finite number, default 5.0), `notice` (bool, default false) | `radio.reboot(at=0.0, down_for=..., notice=...)`. |
| `keepalive_silence` | `for_s` (finite number > 0) | `radio.keepalive_silence(at=0.0, for_seconds=...)`. |

Numeric arguments must be finite: `NaN`, `Infinity`, `-Infinity` (which
permissive JSON parsers accept) are rejected as `invalid_args`, as are
booleans and strings.

## Icom LAN personalities (`--radio ic7610|ic9700|ic7300mk2`, MOR-3907/3910)

All three Icom LAN radios go through ONE generic backend built from the
capability profile (`rigplane.profiles.resolve_radio_profile(model=...)`):
the profile drives the CI-V address (`radio_addr`), the receiver layout
(`dual_receiver` = `receiver_count > 1`) and the `19 00` identity answer.
No per-model branch exists. The IC-7610 keeps
its recorded behaviour unchanged (fidelity `A`); the IC-9700 and IC-7300MK2
are honest *declared* personalities (fidelity `C`) — no recording of either
model exists, and nothing here claims hardware parity.

Honest gaps of the two declared personalities (tier C, profile declarations
only):

- No recording exists: answers beyond the simulator's native CI-V handlers
  are the IC-7610's recorded LAN table (when Pro's bench launcher mounts
  `tests/testkit/ic7610_fakes.py:_answer_table("lan")`) or a NAK. Serve
  itself mounts no table.
- Scope waves are the IC-7610 recording retargeted: the recorded `27 00`
  frames carry the recording's own source address (0x98) and are replayed
  with the personality's CI-V address substituted; the pixel payloads are
  the IC-7610's. A single-receiver personality (IC-7300MK2) keeps MAIN
  waves only and never streams SUB, whatever the scope dual-mode byte says.
- The `19 00` identity is never presented as a verified one. A profile with a
  recorded or documented token (`[identity].expected_ids`, the IC-7610's
  `98`) answers exactly that token and Core verifies it
  (`MockIcomRadio.identity_source == "recorded"`). A profile with none (the
  IC-9700 and IC-7300MK2: their guides list the command but not the reply
  bytes) cannot be verified, and Core refuses commands until `19 00` is
  answered with some bytes, so the personality answers an explicit
  placeholder (`serve.UNVERIFIED_IDENTITY_TOKEN`, `00`: neither the CI-V
  address nor any model's token), marks it (`identity_source == "unverified"`)
  and Core classifies the answer UNVERIFIED, never VERIFIED. The real
  radios' replies are unknown.
- RX audio follows the RX format the client declares in its accepted
  conninfo (codec byte at `0x72`, BE u32 rate at `0x74`): s16 PCM mono or
  stereo is sized as exactly 20 ms per burst (`burst_payloads`: the recorded
  1364/1364/1112 split at 48 kHz stereo, the same proportions scaled for
  other formats). The mono packetization of a real radio is unrecorded, and
  with a file RX source the burst is the source's stereo bytes truncated to
  the negotiated size. Codecs other than s16 PCM keep the recorded stereo
  shape.
- The TX audio path is unrecorded: `/audio/tx` format labelling falls back
  to the profile-default constant and `format: "default"` when nothing was
  captured and nothing learned.
- The discovery reply (`04` I-am-here) carries no model name: a client
  cannot tell the personalities apart from discovery alone, only from the
  `19 00` identity read.

The LAN startup line is typed: `serve.LanStartupFields` / `LanStartupLine`
(TypedDicts, producer side) and `serve.parse_lan_startup(line)` (raises
`ValueError` on an unknown or missing key or a wrong type) are the contract
consumers use instead of guessing keys.

`GET /state` keeps the LAN shape
(`frequency_hz`, `mode`, `ptt`, `session_held`, `login_count`), and the
IC-7610 events serve unchanged on every personality.

## Serial radios (`--radio ic7300`, MOR-3594)

The IC-7300 is served by the stateful serial CI-V fake (`rigplane_testkit/serial/civ_serial.py`),
built from its simulation profile `rigplane_testkit/sim/profiles/ic7300.toml` (MOR-3597) on
real endpoints: a TCP listener usable through pyserial's `socket://` URL — the same open the
production link performs — and, on macOS and Linux, a pseudo-terminal slave path a serial app opens
like a device node. On Windows there is no PTY serial simulation: `pty` is `null` and the TCP
endpoint keeps serving; use `socket://` and test whether the target app accepts it. During a
`usb_vanish` window the PTY's fake connection is dropped while the slave path stays open: an app can
still open it, and reads return no data until the reappear (bytes written inside the window are
dropped; the first bytes after it reopen the fake connection). On TCP, live clients are dropped
(EOF), and a client connecting while vanished is accepted and closed immediately — the open itself
does not fail.

Startup line: same envelope, but `device` (the `socket://` URL) and `pty` (the slave path, or
`null`) replace `host`/`control_port`/`username`.

What the profile gives the served radio: no CI-V echo (the recorded USB port does not echo), the
recorded start state (14.263 MHz, USB, FIL2, scope panel on, wave output off), every reply about
30 ms after its request (recorded median 30.9 ms), and `fidelity` `A` (the recording's divergence
ledger is empty). The scope switches `27 10` (panel) and `27 11` (wave output) are served natively;
while wave output is on, the five recorded noise-floor sweeps (475 bins, 11 packets each) stream in
a loop at the recorded 4.085 sweeps/s. A TCP or PTY link carries no baud, so it is never baud-gated:
it always answers and always carries the scope. Where a test passes a baud to
`CivSerialFake.from_profile(...).opener(baudrate=...)`, the radio answers only at the recorded
19200 (silent at other bauds) and refuses the wave-output enable below 115200, as the bench radio
did (`tests/fixtures/ic7300/evidence.json`). The profile's `gaps` list what is not modelled.

`GET /state` → `{"frequency_hz":int,"mode":int,"ptt":bool,"s_meter":int,"open_count":int,"vanished":bool}`.

### Synthetic radios (`--radio ic7110`, MOR-7004)

The IC-7110 is served the same way as the IC-7300 above — the stateful
serial CI-V fake built from its simulation profile
(`rigplane_testkit/sim/profiles/ic7110.toml`, tier C: no recording, every
reply from the capability profile's declarations plus the assumptions in
the profile's `gaps`). The `19 00` identity answer is the explicit
unverified placeholder (`00`), never verified. The scope is synthetic
(MOR-7005): while wave output is on, whole 11-part USB sweeps built live
from the panel state stream at the assumed 2 sweeps/s, so
`python -m rigplane_testkit.sim serve --radio ic7110` shows the picture
once a client enables the panorama. The served radio takes the profile's
declared writes — tune, mode, VFO select and swap, dualwatch, DATA, scope
views, key and unkey — as the maker's guide describes them. `GET /state`
keeps the serial shape; the profile's `gaps` list what is not modelled.

### Events (all take effect immediately)

| Event | Arguments | Effect |
| --- | --- | --- |
| `set_frequency` | `hz` (int, 1..9999999999) | Sets the fake's frequency. |
| `usb_vanish` | optional `for_s` (finite number > 0) | The device disappears: live TCP clients are dropped (EOF) and a client connecting while it is gone is accepted and closed at once until it reappears (the open does not fail; see the PTY wording above). With `for_s` the reappear is scheduled that far out (cancelled on shutdown) and traced as a `usb_reappear` record when it fires. |
| `usb_reappear` | none | The device opens again immediately. |
| `silence` | `for_s` (finite number > 0) | The port stays open and nothing answers for the window. |

These events validate through the same code path as the IC-7610 ones: a body that cannot be parsed
or sanitised, or names no known event, never reaches a handler, and each handler validates its
arguments before changing anything (400 `invalid_args` on rejection), so a rejected body changes
nothing. IC-7610-only events answer `unsupported`.

## Yaesu CAT radios (`--radio ftx1`, MOR-3602)

The FTX-1 is served by the Yaesu CAT serial fake
(`rigplane_testkit/sim/adapters/yaesu_cat.py`): a `YaesuCatModel` on the simulation engine, seeded
from `tests/fixtures/ftx1/cat_pairs.jsonl` and answering the remaining recorded verbs from that
recording, mounted on the same TCP (`socket://`) and PTY endpoints as the IC-7300 — the serial
section's vanish/reappear behaviour and its Windows note apply unchanged. CAT echo is off. On the
wire, host bytes split on `;` (a partial line is held until its terminator), and a run longer than
64 bytes without a `;` answers `?;` once and is discarded up to the next `;`.

Startup line: the serial envelope (`device`, `pty` instead of `host`/`control_port`/`username`),
with `radio` `"FTX-1"`. `fidelity` is the simulation profile's tier (`A`) only when a fresh model
seeded from the recording still matches every recorded reply outside
`tests/fixtures/ftx1/model_conformance_ledger.json`; any unledgered divergence drops the banner to
`B`, and the startup JSON gains no extra keys.

`GET /state` → `{"frequency_hz":int,"mode":str,"ptt":bool,"s_meter":int,"open_count":int,"vanished":bool}`
— `mode` is the CAT mode name (`"FM"`, ...), not a number.

### Events (all take effect immediately)

| Event | Arguments | Effect |
| --- | --- | --- |
| `set_frequency` | `hz` (int, 1..9999999999) | Sets MAIN's frequency directly on the engine: it bypasses the wire's MEMORY-mode `FA` refusal on purpose (a test control, not a CAT SET); an `hz` outside the FTX-1's frequency ranges is rejected as `invalid_args`. |
| `usb_vanish` | optional `for_s` (finite number > 0) | As in the serial section. |
| `usb_reappear` | none | As in the serial section. |
| `silence` | `for_s` (finite number > 0) | The port stays open; lines are consumed, nothing answers and nothing is applied for the window. |

IC-7610-only events answer `unsupported`. Known gaps (the profile's `gaps` list): no unsolicited
pushes (`AI` SET stores its flag only), and writes were not recorded, so only the natively served
SET verbs (FA FB MD TX AI ST VS AG RG SQ NL GT PA) are modelled — by their CAT command shape and
the manual oracle rows (none exists for AI and VS), not from a capture. A well-formed request with no native handler and no recorded entry, SET or read,
answers `?;`, is counted per request line as an `Unsupported("not_modelled")` coverage gap, and
appears in the serve trace as an `event` record named `not_modelled`. Its `args` contain the request
line, and its `result` is `{"ok":false,"outcome":"unsupported"}`.

## Trace

Every `POST /event` (accepted or rejected) and process start/stop appends
`{"n":int,"t":seconds-since-start,"kind":"start"|"event"|"stop","name":str,
"args":{...},"result":{...}}`. Records are kept in memory (bounded to 10000;
`n` keeps counting past drops) and, with `--trace FILE`, appended as JSON
lines (`sort_keys`, `separators=(",",":")`), flushed per line — including
the final `stop` record written during shutdown.

`t` (real elapsed seconds) is the only time field. The trace is a log of what happened, not a
replay script: a `usb_reappear` record from a `for_s` timer appears when the timer fires, and no
record appears if the timer was cancelled first (by an explicit `usb_reappear`, by a later
`usb_vanish`, or by shutdown). The server itself adds no ephemeral ports to trace
records (the start record carries the `--control` hint, port 0 included);
extra keys a client sends in an event body are recorded in `args` with
non-finite floats (from permissively parsed `NaN`/`Infinity` literals)
replaced by their string spellings — the snapshot, the `--trace` file and
every HTTP response stay strict JSON. Sanitising recurses per nesting
level: past the Python recursion limit the event is rejected with 400
`invalid_args` (traced with empty `args`) before any handler runs.

## Evidence labelling

The startup line carries `"evidence":"simulated"`. `fidelity` is the tier of
the model's evidence: **A** — replay against a real recording of this exact
model (the IC-7610 simulator has recorded conformance; serve derives the
tier from the presence of `tests/fixtures/<radio>/civ_pairs.jsonl`);
**B** — manual oracles only; **C** — profile declarations only (the IC-9700
and IC-7300MK2 LAN personalities).

Planned: `lan_drop` (exact N-second UDP blackout), tracked in MOR-3593.

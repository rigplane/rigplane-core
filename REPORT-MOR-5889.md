# MOR-5889 — USB receive audio after a serial reconnect with a slow USB device list

Worktree `mor5889`, branch `codex/MOR-5889-usb-tree-reconnect`, base 4659ce9010.

Commits:

1. `87d584379f test(MOR-5889): reproduce RX audio failure after serial reconnect with a slow USB tree read`
   — tests only.
2. `76ca40068c fix(MOR-5889): warm the USB device tree when a serial link returns`
   — the fix.
3. `e6a7337561 test(MOR-5889): make the slow USB tree read deterministic`
   — run 2, tests only; rewrites the run-1 test bodies against the same
   seams.

## Run 2 — making the reproduction tests deterministic

**Nothing was run here, as in run 1.** The only local commands were
`ruff check` and `ruff format` on the one changed file
(`tests/test_web_usb_pairing_integration.py`; both pass). Every runtime
statement below is derived from reading the code and is pinned by the
rewritten tests for the coordinator's run on the Mac mini.

### The run-1 nondeterminism, confirmed

The brief's cause checks out. Run 1's fake slow reader ran on a real
worker thread and polled the virtual clock
(`wait_until(lambda: ... clock() - started >= read_duration, interval=0.005)`);
`_finish()`, `clock.elapse()` and `await_until_released()` moved virtual
time without waiting for that thread. So virtual time could pass the
read's due moment — or the whole 5 s topology budget — before the worker
had entered the reader (the CI `len(rig.reads) == 0` failure on the 15 s
held-demand instance) or noticed its due had passed (the 3 s held-demand
"did not settle after 4.999s" failure: the budget elapsed before the
worker recorded its start, so a read that should have fit the budget
finished after it). Which of these happened depended on host thread
scheduling, not on the fix — matching the CI table exactly.

### What run 2 changes (tests only)

One mechanism, `_Mor5889Pump` in the test file; `rigplane/testing/timing.py`
is unchanged — nothing there already does this (`await_until_released`
releases time without gating on worker-thread entry, which is precisely
the race), and the brief asked not to change it unless necessary.

1. The fake reader records its virtual start, signals entry with a
   `threading.Event`, and blocks on a second `threading.Event` until the
   pump releases it. It never polls the clock.
2. The pump is the only way these tests move virtual time. Before every
   0.05 s step it waits for a read the driver has in flight
   (`driver._usb_tree_read`, future not done) to enter the fake reader
   (`await_until`, a real event); a read due at or before the next step
   is released exactly at its due second and awaited until its future is
   done and the loop has settled, before time moves on.
3. Every former time mover goes through the pump: the drop-and-return
   (`_finish` → `pump.finish`), the 8 s client delay, the `audio_start`
   outcome wait and the PCM frame wait (`await_until_released` →
   `pump.wait_for`), the late-read wait, and teardown's disconnect.
4. The budget edge is unambiguous: durations 3/6 s sit 1 s off the 5 s
   budget, 10/15 s sit 2 s off the 13 s (8 + 5) coverage edge, and the
   pump releases exactly at due — each read record pins `started`, `due`,
   `ended` virtual seconds and the tests assert `ended == due`.

One extra seam, for the client-view pin only: the radios build
`AudioSession` and `AudioBus` with real `time.monotonic`, so the session
liveness watchdog compares real stamps. Left that way, the 35-virtual-
second pin would flip to RECOVERING whenever the loaded host had burned 3
real seconds — nondeterministic under the 200x load rule. The rig factory
injects the virtual clock into both together (the documented MOR-607
seam: one clock for the session and the bus heartbeat).

### Virtual start/end of each read

Absolute virtual seconds depend on the connect preamble (deterministic,
but not derivable without running); the records pin them. Relative to the
named events:

- Case A, both commits: the read starts at R = the link's return (after
  the fix the warm read at the reopen record and the re-arm join ONE
  flight — `len(pump.reads) == 1` pins it — so R is inside the sub-second
  identity-gate window after the reopen) and ends at R + read_duration;
  the re-arm's budget expires at R + 5.
- Case B, after the fix: the warm read starts at W = the reopen record
  and ends at W + read_duration. The client's start at W + 8 joins the
  flight (10 s: ends W + 10, inside its W + 13 budget) or uses the cache
  (3 s, 6 s). Out of coverage (15 s, 25 s): the start's budget expires at
  W + 13 with the read ending at W + 15 / W + 25.
- Case B, before the fix: no warm read; the start's own read begins at
  S = the client's `audio_start` (virtual second 8 of the post-return
  window, within one pump step) and ends at S + read_duration; the budget
  expires at S + 5 ≈ 13.

### Corrected table

Case A — held RX demand; identical before and after the fix (run 1's
analysis confirmed; the run-1 CI disagreements were the flake, not the
fix):

| read | at `87d584379f` | at `76ca40068c` |
|---|---|---|
| 3 s | pass — RX back by itself (read ends R + 3 < budget R + 5) | pass — same |
| 6, 10, 15, 25 s | pass — re-arm fails at R + 5; RX down, demand survives; read lands R + read_duration; fresh-channel retry starts RX from it | pass — same |

Case B — channel open, no held demand; `audio_start` 8 s after the link
is ready:

| read | at `87d584379f` (expected) | at `76ca40068c` |
|---|---|---|
| 3 s | pass — the start's own read fits the 5 s budget | pass — served from the warm read's cache |
| 6 s | **RED** — `error` at S + 5 (the start's own read ends S + 6) | pass — warm cache (read ended W + 6) |
| 10 s | **RED** — `error` at S + 5 (ends S + 10) | pass — joins the warm flight (ends W + 10 ≤ W + 13) |
| 15 s | pass — `error` at S + 5, retry succeeds after S + 15 | pass — `error` at W + 13, retry succeeds after W + 15 |
| 25 s | pass — `error` at S + 5, retry succeeds after S + 25 | pass — `error` at W + 13, retry succeeds after W + 25 |

The four RED instances at the test-only commit
(`[6.0-icom]`, `[10.0-icom]`, `[6.0-yaesu]`, `[10.0-yaesu]`) are the
expected RED proof, as in run 1; everything else must pass at both
commits.

### What a client can see in the held-demand case (run 2 pin)

After a failed re-arm (6 s and longer), with no client action — both at
the moment of the failure and 35 virtual seconds later, byte-identical:

- `GET /api/v1/info` → `audioReceive`:
  `{"schemaVersion": 1, "failure": null}`. The web relay's own start
  never failed, so the retained MOR-4279 failure record stays empty.
- `GET /api/v1/runtime` → `audioSession`:
  `{"enabled": true, "state": "recovering", "rxSilent": false,
  "lastEvent": {"state": "recovering", "reason": "rx_silent",
  "leg": "rx", "timestamp": <virtual second of the flip>,
  "rxSilent": false}}`.

So the user DOES get one signal: the session liveness overlay flips to
`recovering` / `rx_silent` once the watchdog has seen 3 (virtual)
seconds of frameless RX — the re-arm's 5 s budget outlives that, so the
flip lands before the failure. But nothing anywhere says WHY, and for
these serial backends nothing acts on it:
`_schedule_audio_silence_repair` returns unless
`backend_id == "rigplane"` (LAN), so the transition is surface-only and
no retry is scheduled; the held demand just waits for the next demand
edge. `audioReceive.failure` never moves. Product behaviour unchanged;
the test pins the view.

### For the coordinator

Same targets as run 1, on the Mac mini, py3.11 AND py3.13, timing tests
also 200x under CPU load; never launch the app there; stop only own
processes by PID:

```
uv run pytest \
  "tests/test_web_usb_pairing_integration.py::test_serial_reconnect_held_rx_demand_slow_usb_tree" \
  "tests/test_web_usb_pairing_integration.py::test_serial_reconnect_delayed_audio_start_slow_usb_tree" \
  -q
```

RED check at `87d584379f`: exactly the four case-B instances above must
fail (`error` instead of `audio_format`); the other sixteen pass. At the
run-2 head all twenty pass. Neighbour suites as listed in run 1.

## Run 1 — the original report

Worktree `mor5889`, branch `codex/MOR-5889-usb-tree-reconnect`, base 4659ce9010.

**Nothing was run here.** This machine is not allowed to run tests or
builds; the only local commands executed were `ruff check` and
`ruff format` on the two changed files (both pass). Everything below about
runtime behaviour is derived from reading the code and is pinned by the
new tests for the coordinator's run on the Mac mini.

## What the tests drive

`tests/test_web_usb_pairing_integration.py`, two tests, each parametrized
over `personality` (icom / yaesu) × `read_duration` (3, 6, 10, 15, 25
virtual seconds). Both families run their **real** serial link —
`SerialCivLink` for the Icom (IC-7300, recorded Windows session
`w1-gtr7-ic7300`), `YaesuCatTransport` for the Yaesu (FTX-1, recorded
macOS session `m1-mini-ic705-ftx1`) — over the shared `_Cable` fake from
`test_serial_link_health.py`, so the MOR-5664 reopen record fires exactly
as in production. The radio's **real** `UsbAudioDriver` runs over the
recorded OS session with `FakeAudioBackend`; the tree reader
(`read_raw_windows` / `read_raw_macos`) is wrapped so a read finishes
`read_duration` virtual seconds after it started (self-timed on the shared
virtual clock, real `threading` worker, no sleeps). The real `WebServer`
serves a real `/api/v1/audio` WebSocket and `/api/v1/info`.

- Case A (`test_serial_reconnect_held_rx_demand_slow_usb_tree`): RX demand
  is held (web relay's `web-audio` session subscription) when the link
  drops. Icom: `_declare_serial_link_down()` + `soft_reconnect()`. Yaesu:
  `disconnect()` + `connect()` — the Yaesu backend has no link watchdog of
  its own, so the owner connect is its drop-and-return path (the same
  model `test_owner_reconnect_audio_non_lan.py` uses).
- Case B (`test_serial_reconnect_delayed_audio_start_slow_usb_tree`):
  the audio channel is open but no RX demand is held; the client sends
  `audio_start` 8 s after the link is ready again.

## Part 1 table

Budget = `usb_driver._USB_TOPOLOGY_TIMEOUT_S` (5 s), the per-start
topology budget; the field report's `treeReadDurationMs` 5000/5032 is this
budget expiring.

### Case A — RX demand held; the radio layer re-arms at the link's return

| read | RX back without user action | later client `audio_start` | failure published |
|---|---|---|---|
| 3 s | **yes** — the re-arm's own read fits the 5 s budget | (RX already live) | none |
| 6 s | **no** — re-arm blows the 5 s budget | yes, after the abandoned read lands in `_last_good_tree` (~6 s after the re-arm), via a demand edge (fresh channel subscribe) | radio layer only: `on_audio_recovery` FAILED (Icom) / WARNING log (Yaesu has no recovery channel); `/api/v1/info` `audioReceive.failure` stays `null` because the web relay's own start never failed |
| 10 s | no | yes (lands ~10 s) | same |
| 15 s | no | yes (lands ~15 s) | same |
| 25 s | no | yes (lands ~25 s) | same |

Identical before and after the fix: the re-arm starts (or joins) a tree
read immediately at the link's return, so the outcome is decided by the
same 5 s budget either way. The warm read started at the reopen record
does exist after the fix and the re-arm joins it
(`_read_usb_tree_bounded` awaits the in-flight flight), but that buys only
the identity-gate head start (sub-second), never enough to matter at these
durations.

### Case B — channel open, no demand held; `audio_start` 8 s after the link is ready

Before the fix (nothing re-reads the tree at the link's return):

| read | the +8 s `audio_start` | later retry | failure published |
|---|---|---|---|
| 3 s | **succeeds** — its own read (started at +8 s) fits the 5 s budget | — | none |
| 6 s | **fails** at +13 s | succeeds after the read lands (+14 s) | `usb_topology_unavailable`, `detail.pairingCheck=device_tree_read_budget_exceeded`, `treeReadCause=native_pending`, `treeReadDurationMs≈5000`, no `treeSource` |
| 10 s | fails at +13 s | succeeds after +18 s | same |
| 15 s | fails at +13 s | succeeds after +23 s | same |
| 25 s | fails at +13 s | succeeds after +33 s | same |

After the fix (a warm read starts at the reopen record, 8 s before the
client acts):

| read | the +8 s `audio_start` | later retry | failure published |
|---|---|---|---|
| 3 s | succeeds from the warm read's cache | — | none |
| 6 s | succeeds from the warm read's cache | — | none |
| 10 s | succeeds by joining the warm flight (lands at +10 s, inside the +13 s budget) | — | none |
| 15 s | **still fails** at +13 s — the read lands at +15 s, past the budget | succeeds after +15 s | same field signature |
| 25 s | still fails at +13 s | succeeds after +25 s | same |

So the warm read fixes Case B for reads up to the client delay plus the
start budget (≈13 s) and cannot fix longer reads or Case A. Fixing those
needs a "waiting for the USB device list" state or a larger budget — both
explicitly out of scope for this run.

One extra code-read finding (not separately pinned): in Case A a duplicate
`audio_start` on the *same* channel does not retry RX — the relay's
session subscription survives, so `AudioBroadcaster.subscribe` sees a live
relay and never re-starts it; only a demand edge (a fresh subscriber or
channel) retries. The test models the retry as a fresh channel.

## Part 2 — what changed and why it is where it is

`src/rigplane/web/server.py` only:

- `WebServer._on_reconnect_attempt` now, on a reopen recorded as
  `open_result == "opened"`, warms the USB tree when audio is wanted.
  The reopen record (`core/reconnect_attempts.py: ReconnectAttemptsCapable`)
  is the one link-return signal both serial families already share, and the
  web server already subscribed to it (MOR-5847). In both families the
  record fires *after* the reconnect invalidated the old tree, so the warm
  read runs under the new link's generation and never resurrects it.
- The warm is gated on "audio wanted": `ConnectionManager.has_connections`
  for the `/api/v1/audio` path (covers WS and WebRTC-datachannel audio
  channels, both registered there), or a bridge running
  (`self._audio_bridge.running`) or about to start
  (`self._deferred_bridge_start`). No audio route, no read.

Named functions added, with the required search notes:

- `WebServer._warm_usb_audio_tree_on_reopen` — searched the existing warm
  path: `UsbAudioDriver.warm_usb_tree`, the backends'
  `warm_usb_audio_tree`, and `WebServer._warm_usb_audio_tree` with its two
  call sites (audio-channel open, bridge start). Nearest existing thing:
  `_warm_usb_audio_tree`. Why it does not fit: its `radio_audio_ready`
  gate is false in the reopen window (the record fires before the identity
  answer completes the latch), which is exactly the head-start window —
  calling it there warms nothing, and relaxing the gate would change the
  pinned channel-open behaviour
  (`test_web_warms_only_ready_providers_with_the_usb_tree_capability`).
- `ConnectionManager.has_connections` — searched for existing
  "an audio channel is open" state: `AudioBroadcaster._clients` (the
  `audio_clients=` runtime payload reads) and any AudioHandler registry
  (none exists). Nearest: `AudioBroadcaster._clients`. Why it does not
  fit: it counts clients that already sent `audio_start`, while Case B is
  precisely an open channel with zero broadcaster clients.

The fix reuses the existing warm read (`UsbAudioDriver.warm_usb_tree`) —
no second reader, cache, or retry loop; no new guard, lock, config option,
or setting. The driver keeps dropping the old tree on every link loss,
reconnect, and disconnect (`invalidate_usb_tree` call sites unchanged).

## What the fix covers, and what it does not

Covers: Case B — an open audio channel (or a running/deferred bridge) with
no held demand — for tree reads up to roughly client-delay + 5 s; the
field's failure (audio start 13–14 s after the link's return, read
exceeding the 5 s budget) is inside that window whenever the read itself
is under ~13 s.

Does not cover: Case A beyond the sub-second identity-gate head start (the
re-arm pays the same 5 s budget against the same slow OS read), and any
single read longer than the window it was started ahead of its consumer.
The table says this plainly; the tests pin both sides.

## Corrections to the brief

- "The Case B tests must fail before this commit and pass after it, for
  the read durations the warm read can cover": the 3 s read already
  succeeds *before* the fix — the +8 s `audio_start`'s own read fits the
  5 s budget. The instances that are RED before and GREEN after are
  exactly read_duration 6 s and 10 s (both personalities). 15 s and 25 s
  fail before and after, as designed, with the field's failure signature
  and a successful retry.
- "an extra warm read gives no head start in that case" (Case A) is
  almost right: the warm read starts at the reopen record, the re-arm
  joins it after the identity gate — a real but sub-second head start that
  changes no outcome. The conclusion stands.
- Verified as stated: `_USB_TOPOLOGY_TIMEOUT_S` is 5 s; `_start_usb_tree_read`
  caches a late result only when the generation still matches;
  `_warm_usb_audio_tree()` runs only at audio-channel open and bridge
  start; both backends invalidate the tree on link loss, reconnect and
  disconnect.

## For the coordinator: what to run

On the Mac mini (never here), per the house rules — py3.11 **and** py3.13,
the timing tests also 200x under CPU load; never launch the app on the
mini outside the test harness; stop only own processes by PID:

```
uv run pytest \
  "tests/test_web_usb_pairing_integration.py::test_serial_reconnect_held_rx_demand_slow_usb_tree" \
  "tests/test_web_usb_pairing_integration.py::test_serial_reconnect_delayed_audio_start_slow_usb_tree" \
  -q
```

RED check at the test-only commit `87d584379f`: the four instances
`test_serial_reconnect_delayed_audio_start_slow_usb_tree[6.0-icom]`,
`[10.0-icom]`, `[6.0-yaesu]`, `[10.0-yaesu]` must fail (the `audio_start`
is answered `error` instead of `audio_format`); every other new instance
passes. At the fix commit `76ca40068c` all twenty pass.

Neighbour suites sharing the touched seams (run at the fix head):

- `tests/test_web_usb_pairing_integration.py` (whole file — shares the
  driver/OS-session seams)
- `tests/test_reconnect_attempts.py` (the `_on_reconnect_attempt` hook
  changed; its radios carry no open audio channel, so the warm must stay
  off there)
- `tests/test_serial_link_health.py` (donor of `_Cable` / `_finish` /
  `_patch_serial_monotonic`)
- `tests/test_owner_reconnect_audio_non_lan.py` (the audio recovery tails)
- `tests/test_yaesu_cat_identity_gate.py`, `tests/test_icom7610_serial_radio.py`
  (fake donors)
- `uv run ruff check src/rigplane/web/server.py tests/test_web_usb_pairing_integration.py`
  and `uv run ruff format --check` on the same paths (already green here)
- `uv run lint-imports` (only `web/server.py` changed in `src/`; it imports
  nothing new)

## Risks the run should watch

- The tests are written against code reading only (no local run allowed).
  The most sensitive pins are the exact published failure detail in Case B
  (`pairingCheck` / `treeReadCause` / `treeReadDurationMs≈5000`) — mirrored
  from `test_cold_web_audio_start_recovers_from_the_original_late_read`
  for Windows and traced through `adapt_macos` (part `macos` → `usb` →
  `device_tree_unavailable` → remapped to `device_tree_read_budget_exceeded`)
  for the Yaesu/macOS side.
- Case A asserts `/api/v1/info` keeps `audioReceive.failure == null` after
  the failed radio-layer re-arm (the relay's own start never failed). If a
  reviewer would rather not pin that absence, drop the two lines; the
  RED/GREEN value of the run does not depend on them.


## Summary

Run 1's reproduction tests were nondeterministic because the fake slow
USB tree read polled the virtual clock from a real worker thread while
the loop moved virtual time without waiting for it; CI failures (zero
reads recorded, reads finishing after their budget) were scheduling
races, not the fix. Run 2 routes every virtual-time movement in these
tests through a single pump: the fake reader blocks on a threading.Event
after recording its virtual start, and the pump waits for worker entry
before each step and releases each read exactly at its due second,
awaiting completion before time moves on. The corrected expectations are
unchanged from run 1's analysis — Case A identical before and after the
fix, Case B red at 6/10 s only at the test-only commit — and the new
client-view pin shows that after a failed re-arm the user sees only
`audioSession.state == "recovering"` / `lastEvent.reason == "rx_silent"`
in `/api/v1/runtime`, while `/api/v1/info` `audioReceive.failure` stays
null and nothing retries on its own. Tests only; no product file,
`timing.py`, or existing commit was touched.

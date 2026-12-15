# TS-2000 TCP responder for N1MM+ — design only

Linear: MOR-3958. One TS-2000 facade for every radio backend.

1. **Existing path.** `RigctldServer` in `src/rigplane/rigctld/server.py` creates `RigctldHandler` when it starts. Reads use state projections then Radio fallbacks (`src/rigplane/rigctld/handler.py`: `_cmd_get_freq`, `_cmd_get_mode`). Setters (`handler.py`: `_cmd_set_freq`, `_cmd_set_mode`) call CommandService through `_execute_write` (`handler.py`); its executor (`_RigctldCommandExecutor` in `handler.py`) calls Radio.set_freq/set_mode.

2. **Design.** A sibling listener reuses that in-process handler, typed commands, CommandService, state/freshness services, queue and session context, preserving readiness/write guards. No second radio connection or rigctld TCP translation. This fits; CommandService handles writes, while reads retain their projection path.

3. **v1.** IF is read-only; FA/FB and MD support reads/sets. Use 11-digit Hz, TS-2000 mode mapping and fixed-width IF with observed RX/TX status. Invalid/unsupported commands or unavailable state return `?;`; successful setters are silent. Receive-only: TX;/RX; return `?;`, never dispatch PTT; transmit support is a separate decision.

FR0/FR1 silently select a connection-local A/B view for IF/MD; FR returns FR0/FR1. Discovery must not switch physical VFOs. FA/FB address A/B. Existing `_resolve_target_vfo` rejects explicit B on single-receiver profiles (`_resolve_target_vfo` in `src/rigplane/rigctld/handler.py`): return an error; any inactive-slot extension belongs in shared capability routing.

AI0 is silent; AI returns AI0; other settings return `?;`, with no unsolicited reports. AG0 returns fixed compatibility value `AG0000;`, without gain control. Supplied N1MM+ trace: connect `FR1;IF;FR0;AI0;`, poll `IF;FA;FB;AG0;` every ~0.5 s, set `FA00014025000;`; no login.

4. **Configuration.** Propose opt-in --ts2000 / --ts2000-port, default 4533, following rigctld's configuration (`RigctldConfig` in `src/rigplane/rigctld/contract.py`; the `--rigctld` arguments in `src/rigplane/cli/__init__.py`). Default 127.0.0.1; honor explicit --ingress-host, avoiding unmanaged rigctld's wildcard default (`_resolve_ingress_hosts` in `src/rigplane/cli/__init__.py`). Reuse web/station/serve lifecycle and fatal bind-failure handling (`_cmd_serve` in `src/rigplane/cli/__init__.py`, including its rigctld bind-failure handling).

Reuse admission/task/cleanup scaffolding (`_admit` in `src/rigplane/rigctld/server.py`); adapt `_readline` (same file) to bounded semicolon framing. Support simultaneous connections, ordered replies, prompt EOF cleanup for ~1 s probes, and close rejected sockets.

5. **Files/tests.** Add `src/rigplane/rigctld/ts2000.py`, `tests/test_ts2000_responder.py`; touch rigctld server/contract/handler, CLI and `docs/api/rigctld.md`. Reuse `CatCommandParser`/`format_command` (both in `src/rigplane/backends/yaesu_cat/parser.py`); add missing 11-digit frequency parsing (`_PLACEHOLDER_REGEX` in `parser.py`) and parser tests.

Replay the trace with exact replies; test read/set round trips, IF fields, FR/AI/AG0, fragmentation/coalescing, parallel clients/probe churn, rejection/EOF/cancellation cleanup, configuration/bind failure, shared rigctld state, capability errors and zero TX/RX dispatch across fake backend families. Verify real N1MM+ RX separately.

Evidence: cited source files read; traffic supplied by owner; [Kenwood manual, pp. 115, 123–125, 127](https://www.kenwood.com/usa/Support/pdf/TS-2000-Owner-Manual.PDF#page=123). Local FR and fixed AG0 are deliberate facade choices.

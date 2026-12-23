---
robots: noindex, follow
---

# Rigctld Server

Client-facing Hamlib NET rigctld-compatible TCP server for rigplane.

Provides a `rigctld`-compatible endpoint that bridges the Hamlib line-based TCP
protocol to a **Radio** instance (from `create_radio`). Clients such as WSJT-X,
JS8Call, fldigi, and `rigctl` connect over TCP (default port 4532) and issue
standard Hamlib CAT commands.

This server is the client-facing compatibility surface. It is separate from any
Hamlib-backed provider RigPlane may use underneath to control long-tail CAT
radios.

## Architecture

```mermaid
graph LR
    A[CAT Client\nWSJT-X / fldigi] -->|TCP 4532| B[RigctldServer]
    B --> C[RigctldHandler]
    C -->|CI-V| D[Radio]
```

`RigctldServer` owns the TCP listener and per-client tasks. `RigctldHandler`
dispatches parsed commands to the **Radio** instance.

---

## Quick Start

### Standalone rigctld server (`rigplane serve`)

```bash
rigplane --model IC-7610 --host 192.168.1.10 --user admin --pass-file ~/.rigplane-pass serve
```

Options:

| Flag | Default | Description |
|------|---------|-------------|
| `--listen ADDR` | `0.0.0.0` | Listen address |
| `--port PORT` | `4532` | TCP port |
| `--read-only` | off | Reject all set commands and all raw `w` / `send_raw` frames (including reads) with `RPRT -22`. The release of transmit (`T 0`) is the exception: it always reaches the radio |
| `--max-clients N` | `10` | Maximum concurrent clients |
| `--cache-ttl S` | `0.2` | Frequency/mode cache TTL (seconds) |
| `--wsjtx-compat` | off | Auto-enable DATA mode on first client connect |
| `--log-level LEVEL` | `INFO` | Logging verbosity |
| `--audit-log PATH` | disabled | Path for JSONL audit log |
| `--rate-limit N` | unlimited | Max commands/second per client. Releasing transmit (`T 0`) is never limited or refused, whatever the window holds |
| `--preset NAME` | — | Apply a named preset (`hamradio`, `digimode`, `serial`, `headless`); user flags override preset values |

### Embedded in the web server (`rigplane web`)

The `web` command starts the rigctld server on port 4532 by default alongside the
HTTP UI. Disable it with `--no-rigctld`, or change the port with `--rigctld-port`.

```bash
rigplane --model IC-7610 --host 192.168.1.10 web --rigctld-port 4533
rigplane --model IC-7610 --host 192.168.1.10 web --no-rigctld
```

### Embedded in Python

```python
import asyncio
from rigplane import create_radio, LanBackendConfig
from rigplane.rigctld import RigctldServer
from rigplane.rigctld.contract import RigctldConfig

async def main() -> None:
    radio_config = LanBackendConfig(host="192.168.1.10", username="admin", password="secret", model="IC-7610")
    async with create_radio(radio_config) as radio:
        config = RigctldConfig(host="0.0.0.0", port=4532)
        async with RigctldServer(radio, config) as server:
            await server.serve_forever()

asyncio.run(main())
```

## Optional TS-2000 TCP facade

Enable `--ts2000` on `web` or `station` for loggers such as N1MM+
that speak Kenwood CAT over TCP. The default endpoint is `127.0.0.1:4533`;
`--ts2000-port` changes the port and `--ingress-host` explicitly changes its
bind address. There is no login. Binding a requested listener must succeed
for startup to continue. `web --no-rigctld --ts2000` runs the facade without
the Hamlib TCP listener.

```bash
rigplane --model IC-7610 --host 192.168.1.10 web --ts2000
```

`src/rigplane/rigctld/server.py: RigctldServer.start` shares one in-process
handler, state services, command service and queue between the two listeners;
it does not open another radio connection. The facade uses the same readiness,
capability and write guards as rigctld. This facade is receive-only: `TX`, `RX`, `KY`
and every command outside the allowlist below return `?;` without dispatching
a radio command. TS-2000 connections do not trigger WSJT-X prewarming.

| Command | Facade behavior |
|---------|-----------------|
| `FA;`, `FB;` | Read A/B frequency as 11 decimal Hz digits |
| `FA00014025000;`, `FB00007050000;` | Set the addressed frequency; success is silent |
| `MD;`, `MD3;` | Read/set mode in the connection's A/B view; success is silent |
| `IF;` | Fixed 38-byte status including terminator, with frequency, mode, local A/B view and observed RX/TX status; unavailable state returns `?;` |
| `FR0;`, `FR1;`, `FR;` | Silently select/query a connection-local view (`FR0;` or `FR1;`); never select a physical VFO |
| `AI0;`, `AI;` | Disable reports silently / answer `AI0;`; other settings return `?;`; no unsolicited reports |
| `AG0;` | Fixed compatibility answer `AG0000;`; no gain control |

Modes are `1` LSB, `2` USB, `3` CW, `4` FM, `5` AM, `6` RTTY, `7` CW reverse
and `9` RTTY reverse. Packet LSB/USB/RTTY reads use their base mode codes.
Other modes return `?;`. Unrepresented IF fields are neutral: four step
spaces, zero RIT/XIT offset and flags, channel, scan, split, tone and shift.
IF never substitutes an assumed RX for missing observed PTT state.

The unavailable-B policy is in
`src/rigplane/rigctld/ts2000.py: Ts2000Protocol._frequency`: when Core cannot
read B, `FB;` returns `?;`. This includes explicit B on single-receiver
profiles. Real N1MM+ RX acceptance remains pending; check whether `?;` causes
the logger to stall or reconnect. If so, the compatibility choice may change
to an `FB` response carrying the `FA` value. B setters remain subject to the
shared capability routing.

Wire fields follow the [Kenwood TS-2000 manual, appendix commands](https://www.kenwood.com/usa/Support/pdf/TS-2000-Owner-Manual.PDF#page=130).
Local FR selection and fixed AG0 are facade choices. The executable contract
is `tests/test_ts2000_responder.py`, including trace replay, shared state,
receive-only dispatch checks across backend profiles and connection cleanup.

---

## `RigctldServer`

```python
from rigplane.rigctld import RigctldServer
```

Asyncio TCP server implementing the hamlib NET rigctld protocol.

### Constructor

```python
RigctldServer(
    radio: Radio,
    config: RigctldConfig | None = None,
)
```

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `radio` | `Radio` | *required* | Connected radio instance (from `create_radio`) |
| `config` | `RigctldConfig \| None` | `None` | Server config; uses `RigctldConfig()` defaults if omitted |

### Context Manager

```python
async with RigctldServer(radio, config) as server:
    await server.serve_forever()
```

Equivalent to calling `start()` on entry and `stop()` on exit.

### Methods

#### `start()`

```python
async def start(self) -> None
```

Start the TCP listener and initialise the command handler.

#### `stop()`

```python
async def stop(self) -> None
```

Close the listener and cancel all active client tasks.

#### `serve_forever()`

```python
async def serve_forever(self) -> None
```

Call `start()` then block until cancelled or `stop()` is called.

#### Releasing transmit (`T 0`)

The release of transmit (`T 0` / `\set_ptt 0`) is never refused, rate-limited,
delayed or dropped by the server, with or without a managed TX authority
(MOR-1814):

- it takes no `--rate-limit` slot;
- it does not wait behind the connection's earlier commands. On a standalone
  server it waits for one thing only: a `T 1` of the same connection that has
  not run yet, which it must not overtake (a managed `T 1` that has not run is
  revoked by its unkey instead). Its reply still takes its wire turn;
- it survives the client's departure: a disconnect or a close at response
  capacity drops every other pending reply, but an unkey already read runs to
  the radio, and a `T 0` already delivered behind the command that closed the
  connection is taken on the way out;
- no handler gate refuses it: `--read-only` and a lost link (`link_down`) let
  it through, and the reply is the write's real result (`RPRT 0` when the
  radio took it, its own error otherwise).

`T 1` and every other command keep their limits, their order and their gates.

### Properties

#### `circuit_breaker_state`

```python
@property
def circuit_breaker_state(self) -> CircuitState | None
```

State of the circuit breaker injected through the constructor's
`_circuit_breaker` test hook, or `None` when none was injected. The server
does not create one.

---

## `RigctldConfig`

```python
from rigplane.rigctld.contract import RigctldConfig
```

Dataclass holding all server configuration.

```python
RigctldConfig(
    host: str = "0.0.0.0",
    port: int = 4532,
    read_only: bool = False,
    max_clients: int = 10,
    client_timeout: float = 300.0,
    command_timeout: float = 2.0,
    cache_ttl: float = 0.2,
    max_line_length: int = 1024,
    poll_interval: float = 0.2,
    wsjtx_compat: bool = False,
    wsjtx_data_mode: int | None = None,
    wsjtx_data_mod_input: int | None = None,
    command_rate_limit: float | None = None,
    ts2000: bool = False,
    ts2000_host: str = "127.0.0.1",
    ts2000_port: int = 4533,
    rigctld_enabled: bool = True,
)
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `host` | `str` | `"0.0.0.0"` | TCP listen address |
| `port` | `int` | `4532` | TCP port |
| `read_only` | `bool` | `False` | Reject all set commands and all raw `w` / `send_raw` frames (including reads) with `RPRT -22`. `T 0` (PTT off) is the exception: it always reaches the radio |
| `max_clients` | `int` | `10` | Maximum concurrent TCP connections |
| `client_timeout` | `float` | `300.0` | Seconds of inactivity before idle disconnect |
| `command_timeout` | `float` | `2.0` | Per-command CI-V timeout in seconds |
| `cache_ttl` | `float` | `0.2` | Maximum age (seconds) for cached frequency/mode values |
| `max_line_length` | `int` | `1024` | Maximum bytes per command line (OOM guard) |
| `poll_interval` | `float` | `0.2` | Unused: no code reads this field |
| `wsjtx_compat` | `bool` | `False` | Auto-enable DATA mode on first client connect |
| `wsjtx_data_mode` | `int \| None` | `None` | Explicit DATA sub-mode for packet modes |
| `wsjtx_data_mod_input` | `int \| None` | `None` | Optional DATAx modulation source |
| `command_rate_limit` | `float \| None` | `None` | Max commands/second per client; `None` = unlimited. `T 0` (PTT off) is never limited and takes no slot |
| `ts2000` | `bool` | `False` | Enable the receive-only TS-2000 TCP facade |
| `ts2000_host` | `str` | `"127.0.0.1"` | TS-2000 listen address |
| `ts2000_port` | `int` | `4533` | TS-2000 TCP port |
| `rigctld_enabled` | `bool` | `True` | Enable the Hamlib rigctld listener; independent of `ts2000` |

---

## `RigctldHandler`

```python
from rigplane.rigctld.handler import RigctldHandler
```

Dispatches parsed rigctld commands to the **Radio** instance. Handles the read-only gate,
frequency/mode cache, and translates rigplane exceptions to Hamlib error codes.

### Constructor

```python
RigctldHandler(
    radio: Radio,
    config: RigctldConfig,
    *,
    state_store: StateStore | None = None,
    state_model_service: StateModelService | None = None,
    managed_tx_authority: ManagedTxAuthority | None = None,
    command_queue: CommandQueue | None = None,
    command_service: CommandService | None = None,
)
```

| Parameter | Type | Description |
|-----------|------|-------------|
| `radio` | `Radio` | Connected radio instance (from `create_radio`) |
| `config` | `RigctldConfig` | Server configuration |
| `state_store` | `StateStore \| None` | State store for reads; if omitted, the radio's own store when it has one, else a private one |
| `state_model_service` | `StateModelService \| None` | Optional state model service |
| `managed_tx_authority`, `command_queue`, `command_service` | | Managed-transmit wiring; pass all three or none (`ValueError` otherwise) |

### Methods

#### `execute()`

```python
async def execute(self, cmd: RigctldCommand) -> RigctldResponse
```

Execute a parsed rigctld command and return the response.

Applies the read-only gate for set commands and all `send_raw` frames (never to
`T 0`), looks up the handler in the dispatch table, and translates exceptions:

| Exception | Hamlib code |
|-----------|-------------|
| `ConnectionError` | `EIO` (-6) |
| `TimeoutError` | `ETIMEOUT` (-5) |
| `ValueError` | `EINVAL` (-1) |
| Any other | `EINTERNAL` (-7) |

### Supported Commands

| Short | Long | Direction | Description |
|-------|------|-----------|-------------|
| `f` | `get_freq` | GET | Frequency in Hz |
| `F` | `set_freq` | SET | Frequency in Hz |
| `m` | `get_mode` | GET | Mode string + passband Hz |
| `M` | `set_mode` | SET | Mode string + optional passband |
| `t` | `get_ptt` | GET | PTT state (0/1) |
| `T` | `set_ptt` | SET | PTT on/off |
| `v` | `get_vfo` | GET | Current VFO name (`VFOA`) |
| `V` | `set_vfo` | SET | Accepted/ACKed; current backend keeps single-VFO operation |
| `j` | `get_rit` | GET | RIT offset from live radio state |
| `l` | `get_level` | GET | Level read (`STRENGTH`, `RFPOWER`, `SWR`, `AF`, `RF`, etc.) |
| `L` | `set_level` | SET | Level write (`RFPOWER`, `AF`, `RF`, `NR`, `NB`, etc.) |
| `u` | `get_func` | GET | Function read (`NB`, `NR`, `COMP`, `VOX`, etc.) |
| `U` | `set_func` | SET | Function write (`NB`, `NR`, `COMP`, `VOX`, etc.) |
| `s` | `get_split_vfo` | GET | Split VFO status |
| `S` | `set_split_vfo` | SET | Accepted/ACKed (compat path) |
| `i` | `get_split_freq` | GET | Split TX frequency in Hz (profile-declared split target) |
| `I` | `set_split_freq` | SET | Split TX frequency in Hz (profile-declared split target) |
| `x` | `get_split_mode` | GET | Split TX mode + passband Hz (profile-declared split target) |
| `X` | `set_split_mode` | SET | Split TX mode + optional passband (profile-declared split target) |
| `q` | `quit` | CTL | Close connection |
| `\dump_state` | `dump_state` | CTL | Capability block; the mode masks are the profile's advertised mode list |
| `1` | `dump_caps` | CTL | Alias for `dump_state` |
| `\get_info` | `get_info` | CTL | Rig info string |
| `\chk_vfo` | `chk_vfo` | CTL | VFO mode check |
| `\get_powerstat` | `get_powerstat` | CTL | Power status (always 1) |
| `\power2mW` | `power2mW` | CTL | Normalised power → milliwatts, scaled by the radio profile's rated maximum (`[power].max_watts`) |
| `\mW2power` | `mW2power` | CTL | Milliwatts → normalised power, on the same rated maximum |
| `\get_lock_mode` | `get_lock_mode` | CTL | Lock mode (always 0) |
| `w` | `send_raw` | CTL | Raw CI-V passthrough (hex in, hex out) |

`I` and `X` call the runtime's relative-VFO write APIs with `selected=False`;
support comes from the profile's declared write commands. On the IC-7300,
IC-7300MK2 and IC-705 this targets the unselected A/B slot. On the IC-7610,
`[vfo].split_tx_target = "sub_receiver"` targets physical SUB regardless of
operator selection. On the IC-9700, `"main_unselected"` targets the unselected
A/B slot within MAIN, leaving the independent SUB band untouched. IC-9700
satellite/memory modes are not added; radio refusals remain errors.
`S 1 VFOB` enables split without changing operator RX selection. They use the existing FREQUENCY and MODE TX-safe classifications.
In bundled managed mode each write is one ordered command-queue entry;
standalone handlers call the same runtime API directly. An explicit radio
refusal returns `RPRT -9`, an unavailable write returns `RPRT -11`, and a
timeout returns `RPRT -5`. Dual-RX profiles without a declared split target
(default `"none"`) retain `RPRT -4` for `I`/`i`/`X`/`x`.
See `handler.py: _RigctldCommandExecutor._execute_managed_split_write`,
`handler.py: RigctldHandler._execute_set_split_freq`, and
`handler.py: RigctldHandler._execute_set_split_mode`.

`i`/`x` read the live unselected tuple. Successful relative writes publish no
pending overlay. Plain USB/LSB explicitly clear DATA, including when the
previous IC-7610 DATA value was D2/D3. Packet modes explicitly enable DATA
in the same frame. Other modes preserve DATA; an omitted or zero passband
preserves the target filter.
Omitted filter/DATA fields are filled from runtime readback before the write.
When fields need preserving, the runtime checks the selection epoch before
readback and before the SET call. A selection operation still in progress or
a changed epoch returns `ERJCTED` (`RPRT -9`); retry `X` after selection settles.
The epoch is pinned once for the whole write and re-validated on every
attempt and after the readback, so a selection change during the write —
between attempts, or one that completes while the SET is already applied —
fails the write (`RPRT -11`) instead of redirecting a retry at a different
physical VFO or reporting success for the old topology; the client must
re-read.
The epoch tracks selection, swap and equalize operations through the
runtime's own selection methods.
The check is followed by awaits in the send path. Raw `w` and other direct
writers are outside this epoch check.

**Concurrent writes during a preserved `X` (two clients on one radio).**
An `X` that does not carry both DATA and filter explicitly (an omitted or
`0` passband, or a mode other than USB/LSB/packet modes with a passband)
reads the target DATA and filter first and writes them back in the SET.
That whole read → SET → readback runs inside a commander interference
scope (`commands/commander.py: IcomCommander.interference_scope`,
`_dual_rx_runtime.py: DualRxRuntimeMixin.write_relative_vfo_mode`): any
non-BACKGROUND command another client dispatches between the read and
the SET — through the commander queue or as a direct raw CI-V
transaction (HTTP `POST /api/v1/civ/transaction`), which reaches the
wire without entering the queue — marks the scope, the SET is refused
before the wire (the pre-wire refusal, the only retryable one), and the
write retries from the read — up to three attempts, then `X` fails with
a retryable error. Once a SET has been sent it is never sent twice: a
staleness detected behind the send — interference while the SET's ACK
is pending — fails `X` with an I/O error (`RPRT -6`) instead of
repeating the SET, and interference behind an acknowledged SET is
decided by the readback, a consistent readback succeeds and a
contradictory one fails.
No command is delayed or reordered, so TX releases
are unaffected. USB/LSB and packet modes with a positive passband send
DATA and filter explicitly and do not read first.
See `handler.py: RigctldHandler._cmd_get_split_freq`,
`handler.py: RigctldHandler._cmd_get_split_mode`, and
`_dual_rx_runtime.py: DualRxRuntimeMixin.write_relative_vfo_mode`.

**Mode strings** accepted/returned by `get_mode`/`set_mode` are profile-driven:
the accepted set is the profile's advertised mode list — the same names the
`\dump_state` mode masks advertise. Each native mode from the profile's
`[modes].list` is served under its Hamlib name (its `[modes.entries]` `hamlib`
override where declared, else the native name itself when that name has a
Hamlib mask bit). `USB`, `LSB`, `CW`, `CWR`, `RTTY`, `RTTYR`, `AM`, `FM` are
typical; `WFM` only where the profile lists it (e.g. IC-705; the FTX-1 and
FT-991A profiles omit it, so `M WFM 0` answers `RPRT -1` there). On radios
with DATA-mode commands, `PKTUSB`/`PKTLSB` are accepted as DATA overlay
aliases for USB/LSB (mapped to/from CI-V DATA mode). A mode outside the
advertised set is refused with `RPRT -1`; `PKTRTTY` is not a Hamlib mode, so
`M PKTRTTY 0` answers `RPRT -1` on every profiled radio.

**Level names** for `get_level`:

| Name | Returns | Range |
|------|---------|-------|
| `STRENGTH` | S-meter in dBm (−54 to +60) | −54 … +60 |
| `RFPOWER` | Normalised RF power | 0.0 … 1.0 |
| `SWR` | SWR ratio | 1.0 … 5.0 |
| `AF`, `RF`, `SQL`, `NR`, `NB`, `COMP`, `MICGAIN`, `MONITOR_GAIN` | Normalised float | 0.0 … 1.0 |
| `RFPOWER_METER`, `COMP_METER`, `ID_METER`, `VD_METER` | Normalised float | 0.0 … 1.0 |
| `KEYSPD` | Key speed (WPM) | radio-dependent int |
| `CWPITCH` | CW pitch (Hz) | radio-dependent int |
| `PREAMP` | Preamp level in dB | 0 / 12 / 20 |
| `ATT` | Attenuator in dB | the profile's attenuator values (e.g. 0–45 in 3 dB steps on the IC-7610) |

**Writable levels** for `set_level`:

`RFPOWER`, `AF`, `RF`, `SQL`, `NR`, `NB`, `COMP`, `MICGAIN`, `MONITOR_GAIN`,
`KEYSPD`, `CWPITCH`, `PREAMP`, `ATT`.

**Function names** for `get_func` / `set_func`:

`NB`, `NR`, `COMP`, `VOX`, `TONE`, `TSQL`, `ANF`, `LOCK`, `MON`, `APF`.

### `w` / `send_raw` passthrough

Send raw CI-V bytes and return raw response bytes (space-separated uppercase hex).

With `--read-only`, all `w` / `send_raw` frames are refused with `RPRT -22`,
including raw read requests and a raw PTT-off frame (only the typed `T 0` passes
the gate, see *Releasing transmit*); use structured read commands instead. The gate in
`src/rigplane/rigctld/handler.py: RigctldHandler.execute` does not inspect frame
contents. Covered by `tests/test_rigctld_handler.py: test_read_only_raw_passthrough`.

Accepted input formats:

1. Space-separated tokens:

   ```text
   w FE FE 98 E0 03 FD
   ```

2. Single escaped argument:

   ```text
   w \xFE\xFE\x98\xE0\x03\xFD
   ```

Behavior details:

- If backend exposes `_send_civ_raw`, command forwards bytes as-is.
- On transport timeout (`rigplane.exceptions.TimeoutError` or `asyncio.TimeoutError`),
  the handler answers `ETIMEOUT` (`RPRT -5`) with no values: the radio never
  replied, so there is no evidence the raw frame was applied. (Before
  MOR-1882 this answered a successful empty response.)
- A backend that returns no response object at all still produces a
  successful empty response — that is a completed write, not a timeout.
  On the shipped Icom backend the rigctld path always waits for a reply or
  an ACK, so in practice that branch belongs to the handler contract rather
  than to any current backend.
- If backend does not implement `_send_civ_raw`, returns `ENIMPL` (`RPRT -4`).

---

## `CircuitBreaker`

```python
from rigplane.rigctld.circuit_breaker import CircuitBreaker, CircuitState
```

State-machine circuit breaker wrapping CI-V command execution. `RigctldServer`
uses one only when it is injected through its `_circuit_breaker` test hook; the
server does not create one.

### States

```mermaid
stateDiagram-v2
    [*] --> CLOSED
    CLOSED --> OPEN : failure_threshold consecutive failures
    OPEN --> HALF_OPEN : recovery_timeout elapsed
    HALF_OPEN --> CLOSED : probe success
    HALF_OPEN --> OPEN : probe failure
```

### `CircuitState` enum

| Value | Description |
|-------|-------------|
| `CLOSED` | Normal operation; commands pass through |
| `OPEN` | Fast-fail; commands rejected immediately |
| `HALF_OPEN` | One probe allowed to test connectivity |

### Constructor

```python
CircuitBreaker(
    failure_threshold: int = 3,
    recovery_timeout: float = 5.0,
)
```

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `failure_threshold` | `int` | `3` | Consecutive failures before opening |
| `recovery_timeout` | `float` | `5.0` | Seconds in OPEN before transitioning to HALF_OPEN |

**Raises:** `ValueError` if `failure_threshold < 1` or `recovery_timeout <= 0`.

### Methods

#### `allow_request()`

```python
def allow_request(self) -> bool
```

Return `True` if a command may proceed. Returns `False` only when OPEN.

#### `record_success()`

```python
def record_success(self) -> None
```

Record a successful command. Resets failure counter and closes the circuit.

#### `record_failure()`

```python
def record_failure(self) -> None
```

Record a failed command. Increments the counter (CLOSED) or re-opens (HALF_OPEN).

### Properties

| Property | Type | Description |
|----------|------|-------------|
| `state` | `CircuitState` | Current state (may trigger OPEN→HALF_OPEN on read) |
| `consecutive_failures` | `int` | Failures since last success |
| `failure_threshold` | `int` | Threshold to open the circuit |
| `recovery_timeout` | `float` | Seconds before OPEN→HALF_OPEN |

---

## `StateCache`

```python
from rigplane.rigctld.state_cache import StateCache
```

Last-known radio state with per-field monotonic timestamps. Not thread-safe;
all access must occur on the same asyncio event loop.

### Cached Fields

| Field | Type | Description |
|-------|------|-------------|
| `freq` | `int` | VFO-A frequency in Hz |
| `mode` | `str` | Hamlib mode string (e.g. `"USB"`) |
| `filter_width` | `int \| None` | IC-7610 filter number (1–3) or `None` |
| `data_mode` | `bool` | DATA mode state (True = DATA1 active) |
| `vfo` | `str` | Current VFO name (always `"VFOA"`) |
| `ptt` | `bool` | PTT state |
| `s_meter` | `int \| None` | Raw S-meter value (0–241) |
| `rf_power` | `float \| None` | Normalised RF power (0.0–1.0) |
| `swr` | `float \| None` | SWR meter value |
| `alc` | `float \| None` | ALC meter value |
| `rf_gain` | `float \| None` | RF gain (0–255) |
| `af_level` | `float \| None` | AF level (0–255) |
| `attenuator` | `int \| None` | Attenuator level in dB |
| `preamp` | `int \| None` | Preamp level (0=off, 1=PREAMP1, 2=PREAMP2) |

Each field has a corresponding `<field>_ts` float timestamp (`time.monotonic()`);
`0.0` means the field has never been written.

### Key Methods

#### `is_fresh()`

```python
def is_fresh(self, field: CacheField, max_age_s: float) -> bool
```

Return `True` if `field` was updated within `max_age_s` seconds.

#### `snapshot()`

```python
def snapshot(self) -> dict[str, object]
```

Return all cached values and their ages (`<field>_age` in seconds, or `None` if
never written).

#### Update helpers

| Method | Description |
|--------|-------------|
| `update_freq(freq)` | Store new frequency |
| `invalidate_freq()` | Force next read to hit the radio |
| `update_mode(mode, filter_width)` | Store mode and filter |
| `invalidate_mode()` | Force next read to hit the radio |
| `update_ptt(ptt)` | Store PTT state |
| `update_s_meter(value)` | Store raw S-meter value |
| `update_rf_power(value)` | Store normalised RF power |
| `update_data_mode(on)` | Store DATA mode state |
| `invalidate_data_mode()` | Force next read to hit the radio |
| `update_swr(value)` | Store SWR value |
| `update_alc(value)` | Store ALC value |
| `update_rf_gain(value)` | Store RF gain |
| `update_af_level(value)` | Store AF level |
| `update_attenuator(value)` | Store attenuator dB |
| `update_preamp(value)` | Store preamp level |

---

## Protocol Internals

### `parse_line()`

```python
from rigplane.rigctld.protocol import parse_line

def parse_line(line: bytes) -> RigctldCommand
```

Parse a raw rigctld command line into a `RigctldCommand`. Raises `ValueError` on
unknown commands or wrong argument counts.

### `format_response()`

```python
def format_response(
    cmd: RigctldCommand,
    resp: RigctldResponse,
    session: ClientSession,
) -> bytes
```

Format a response for wire transmission. Respects `session.extended_mode` —
normal mode returns bare values or `RPRT <code>`, extended mode echoes the
command name and always appends `RPRT <code>`.

### `format_error()`

```python
def format_error(code: int) -> bytes
```

Format a bare Hamlib error response, e.g. `b'RPRT -1\n'`.

---

## Shared Dataclasses

### `RigctldCommand`

```python
from rigplane.rigctld.contract import RigctldCommand
```

Frozen dataclass representing a parsed client command.

| Attribute | Type | Description |
|-----------|------|-------------|
| `short_cmd` | `str` | Single-char command (e.g. `'f'`, `'F'`) |
| `long_cmd` | `str` | Long-form name (e.g. `'get_freq'`) |
| `args` | `tuple[str, ...]` | String arguments |
| `is_set` | `bool` | `True` for write/set commands |
| `vfo_arg` | `str \| None` | Leading VFO label (`VFOA`/`VFOB`/`currVFO`) sent under Hamlib `chk_vfo=1`, stripped from `args`; else `None` |

### `RigctldResponse`

```python
from rigplane.rigctld.contract import RigctldResponse
```

Mutable dataclass representing the response to send back to the client.

| Attribute | Type | Description |
|-----------|------|-------------|
| `values` | `list[str]` | Response lines for get commands |
| `error` | `int` | Hamlib error code (0 = success) |
| `cmd_echo` | `str` | Command echo string for extended protocol |
| `ok` | `bool` | `True` when `error == 0` (property) |

---

## Audit Logging

### `AuditRecord`

```python
from rigplane.rigctld.audit import AuditRecord
```

Immutable dataclass capturing a single command execution.

| Attribute | Type | Description |
|-----------|------|-------------|
| `timestamp` | `str` | ISO 8601 UTC timestamp |
| `client_id` | `int` | Server-assigned client identifier |
| `peername` | `str` | `"host:port"` of the TCP client |
| `cmd` | `str` | Short command string |
| `long_cmd` | `str` | Long command name |
| `args` | `tuple[str, ...]` | Command arguments |
| `vfo` | `str \| None` | Leading VFO token (`"VFOA"`, `"VFOB"`, `"currVFO"`, …) when the client uses `chk_vfo=1` mode, else `None` |
| `duration_ms` | `float` | Wall-clock execution time in ms |
| `rprt` | `int` | Hamlib `RPRT` code |
| `is_set` | `bool` | `True` for write commands |

### `RigctldAuditFormatter`

```python
from rigplane.rigctld.audit import RigctldAuditFormatter, AUDIT_LOGGER_NAME
```

`logging.Formatter` subclass that serialises `AuditRecord` entries as a single
JSON line. Attach it to a handler on the `rigplane.rigctld.audit` logger:

```python
import logging
from rigplane.rigctld.audit import AUDIT_LOGGER_NAME, RigctldAuditFormatter

fh = logging.FileHandler("audit.jsonl")
fh.setFormatter(RigctldAuditFormatter())
logging.getLogger(AUDIT_LOGGER_NAME).addHandler(fh)
```

Example output line:

```json
{"timestamp": "2026-03-03T12:00:00.000Z", "client_id": 1, "peername": "127.0.0.1:54321", "cmd": "F", "long_cmd": "set_freq", "args": ["14074000"], "duration_ms": 18.4, "rprt": 0, "is_set": true}
```

---

## `HamlibError`

```python
from rigplane.rigctld.contract import HamlibError
```

`IntEnum` of standard Hamlib error codes.

| Name | Value | Meaning |
|------|-------|---------|
| `OK` | 0 | Success |
| `EINVAL` | -1 | Invalid parameter |
| `ECONF` | -2 | Invalid configuration |
| `ENOMEM` | -3 | Memory shortage |
| `ENIMPL` | -4 | Function not implemented |
| `ETIMEOUT` | -5 | Communication timed out |
| `EIO` | -6 | I/O error |
| `EINTERNAL` | -7 | Internal Hamlib error |
| `EPROTO` | -8 | Protocol error |
| `ERJCTED` | -9 | Command rejected by the rig |
| `ETRUNC` | -10 | Argument truncated |
| `ENAVAIL` | -11 | Function not available |
| `ENTARGET` | -12 | VFO not targetable |
| `BUSERR` | -13 | Bus error (CI-V collision) |
| `BUSBUSY` | -14 | Bus busy (CW keying) |
| `EARG` | -15 | Invalid argument |
| `EVFO` | -16 | Invalid VFO |
| `EDOM` | -17 | Domain error |
| `EDEPRECATED` | -18 | Deprecated function |
| `ESECURITY` | -19 | Security error |
| `EPOWER` | -20 | Rig not powered on |
| `EEND` | -21 | Not end of list |
| `EACCESS` | -22 | Permission denied (read-only mode) |

---

## `run_rigctld_server()`

```python
from rigplane.rigctld.server import run_rigctld_server

async def run_rigctld_server(radio: Radio, **kwargs) -> None
```

Convenience coroutine: create a `RigctldServer` from keyword arguments (forwarded
to `RigctldConfig`) and run it forever.

```python
await run_rigctld_server(radio, host="0.0.0.0", port=4532, read_only=True)
```

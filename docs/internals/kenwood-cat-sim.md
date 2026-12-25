# Kenwood CAT Emulator Behaviour Specification and Test Plan (MOR-6661)

## 1. Purpose, Boundary, Licence Rule, and Sources

- **Purpose**: Define the wire behaviour, data-driven simulator design, and pre-release `rigctld` write-safety test plan for Kenwood CAT radios (`TS-590SG` and `TS-890S` first; `TS-480` and `TS-2000` later) in `rigplane_testkit/sim/`. This prevents regressions of MOR-6660, where a `rigctld` power-level read caused Hamlib to write `PC000;` / `PC255;` to the radio.
- **Open-core boundary**: All code and data live in `rigplane_testkit/` (dev/test tooling excluded from the published `rigplane` wheel). No proprietary `rigplane-pro` code or customer logic belongs here.
- **Licence rule**: `rigplane-core` is MIT-licensed. Every protocol fact below is derived solely from Kenwood's published PC Control Command Reference Guides. No GPL/AGPL/LGPL emulators or Hamlib source code were consulted.
- **Sources** (printed page $N$ = PDF page $N+1$):
  - **TS-590SG Guide**: *TS-590S / TS-590SG PC Control Command Reference Guide*, B5A-0316-00, October 23, 2014 (<https://www.kenwood.com/i/products/info/amateur/pdf/ts_590_g_pc_command_e.pdf>, 33 PDF pages).
  - **TS-890S Guide**: *TS-890S PC Control Command Reference Guide*, August 30, 2018 (<https://kasc.kenwood.com/files/prod/3340/5/ts890_pc_command_e.pdf>, 78 PDF pages).

---

## 2. Behaviour List

Defaults are "not stated in the guide" unless explicitly noted. Verbs marked **(expected)** are inferred from `src/rigplane/backends/rigctld_client/radio.py` (`set_mode` / `M <mode> <passband>`) and must be confirmed by the observation run.

### 2.1 Identity and Session

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `ID` | `ID;` | — (read-only) | `ID` + `P1`(3) + `;` | `021` (590S), `023` (590SG); `024` (890S). Default: fixed per model. | p. 14 | p. 36 | Model ID differs (`023` vs `024`). |
| `AI` | `AI;` | `AI` + `P1`(1) + `;` | `AI` + `P1`(1) + `;` | `0`=OFF, `2`=ON (no backup), `4`=ON (with backup). TS-890S: `1`/`3` unused; initial state OFF (p. 2). TS-590SG default: not stated. | p. 4 | p. 4 | TS-890S tracks AI per port (USB/COM/LAN) and notes `1`/`3` unused. |
| `PS` | `PS;` | `PS` + `P1`(1) + `;` | `PS` + `P1`(1) + `;` | 590SG set/ans: `0`=OFF, `1`=ON, `9`=OFF (low-current). 890S set: `0`/`1`; ans adds `2`..`6` (powering off/on, timer states). Default: not stated. | p. 22 | p. 55 | `PS9;` is 590SG-only; `2`..`6` responses and `PS3;`→`PS1;` wake sequence are 890S-only. |

### 2.2 Frequency, Mode, and Filter Width

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `FA` | `FA;` | `FA` + `P1`(11) + `;` | `FA` + `P1`(11) + `;` | 11-digit Hz, zero-padded left. Default: not stated. | p. 12 | p. 32 | Identical wire shape. |
| `FB` | `FB;` | `FB` + `P1`(11) + `;` | `FB` + `P1`(11) + `;` | 11-digit Hz, zero-padded left. Default: not stated. | p. 12 | p. 32 | Identical wire shape. |
| `IF` | `IF;` | — (read-only) | `IF` + 35 chars + `;` (38 total; see field table) | See field table below. Fails in Data mode on 590SG. | p. 15 | Absent | Present on TS-590SG; **absent** from TS-890S guide. |
| `MD` | `MD;` | `MD` + `P1`(1) + `;` | `MD` + `P1`(1) + `;` | `1`=LSB, `2`=USB, `3`=CW, `4`=FM, `5`=AM, `6`=FSK, `7`=CW-R, `9`=FSK-R (`0`/`8`=none/fail). | p. 17 | Absent | Replaced by `OM` on TS-890S. |
| `DA` | `DA;` | `DA` + `P1`(1) + `;` | `DA` + `P1`(1) + `;` | `0`=DATA OFF, `1`=DATA ON (valid in LSB/USB/FM/AM; error in CW/FSK). | p. 7 | Absent | Replaced by `OM` on TS-890S. |
| `OM` | Absent | `OM` + `P1`(1) + `P2`(1) + `;` | `OM` + `P1`(1) + `P2`(1) + `;` | `P1`: `0`=left, `1`=right (read `OM`+`P1`+`;`; ignored on set). `P2`: `1`..`7`,`9` as `MD`, plus `A`=PSK, `B`=PSK-R, `C`=LSB-D, `D`=USB-D, `E`=FM-D, `F`=AM-D. | Absent | p. 52 | TS-890S only; combines `MD` + `DA` + PSK. |
| `SF` | Absent | `SF` + `P1`(1) + `P2`(11) + `P3`(1) + `;` | `SF` + `P1`(1) + `P2`(11) + `P3`(1) + `;` | `P1`: `0`=VFO A, `1`=VFO B (read `SF`+`P1`+`;`). `P2`: 11-digit Hz. `P3`: `OM` mode char (labelled `P2` in guide's parameter list). | Absent | p. 60 | TS-890S only; no AI auto-push. |
| `FW` **(expected)** | `FW;` (590SG) / `FW`+`P1`(1)+`;` (890S) | `FW` + `P1`(4) + `;` (590SG) / `FW` + `P1`(1) + `P2`(1) + `;` (890S) | Same as set | 590SG: `0000`–`9999` Hz (CW/FSK stepped, rounds down; FM `0000`/`0001`; invalid in SSB/AM). 890S: FM only, `P1` target `0`/`1`, `P2` `0`=Normal/`1`=Narrow. | p. 13 | p. 35 | Completely different width, syntax, and mode scope. |
| `SH` **(expected)** | `SH;` (590SG) / `SH`+`P1`(1)+`;` (890S) | `SH`+`P1`(2)+`;` (590SG) / `SH`+`P1`(1)+`P2`(3)+`;` (890S) | Same as set | 590SG: `00`–`99` index (clamped to mode max). 890S: `P1` `0`=set/`1`=preset, `P2` 3-digit index (`000`–`160`, `999`=init; error on unassigned ID). | p. 25 | p. 61 | 2-digit index vs 1-digit type + 3-digit index. |
| `SL` **(expected)** | `SL;` (590SG) / `SL`+`P1`(1)+`;` (890S) | `SL`+`P1`(2)+`;` (590SG) / `SL`+`P1`(1)+`P2`(2)+`;` (890S) | Same as set | 590SG: `00`–`99` index (clamped to mode max). 890S: `P1` `0`=set/`1`=preset, `P2` 2-digit index (`00`–`35`, `99`=init; error on unassigned ID). | p. 25 | p. 62 | 2-digit index vs 1-digit type + 2-digit index. |
| `FL` / `FL0`–`FL3` **(expected)** | `FL;` (590SG) / `FL0`–`FL3` (890S) | `FL`+`P1`(1)+`;` (590SG) / `FL0`–`FL3` (890S) | `FL`+`P1`(1)+`;` (590SG) | 590SG: `1`=Filter A, `2`=Filter B. 890S splits into `FL0` (A/B/C + 270 Hz opt), `FL1` (roofing), `FL2` (shape), `FL3` (AF type). | p. 12 | p. 32–33 | Single 2-state `FL` on 590SG vs `FL0`–`FL3` family on 890S. |

#### `IF;` Field-by-Field Layout (TS-590SG, `ts590sg.pdf` p. 15; absent on TS-890S)

| 1-based chars | Field | Width | Format / Values |
| --- | --- | --- | --- |
| 1–2 | Prefix | 2 | `IF` |
| 3–13 | `P1` | 11 | Displayed frequency in Hz, zero-padded left |
| 14–18 | `P2` | 5 | Five ASCII spaces (`     `) |
| 19–23 | `P3` | 5 | RIT/XIT offset (`±9990` Hz: sign + 4 digits) |
| 24 | `P4` | 1 | RIT state (`0`=OFF, `1`=ON) |
| 25 | `P5` | 1 | XIT state (`0`=OFF, `1`=ON) |
| 26 | `P6` | 1 | Memory channel hundreds digit (space if `< 100`) |
| 27–28 | `P7` | 2 | Memory channel `00`–`99` |
| 29 | `P8` | 1 | **TX/RX flag**: `0`=RX, `1`=TX |
| 30 | `P9` | 1 | Operating mode (per `MD`: `1`–`7`, `9`) |
| 31 | `P10` | 1 | Function (per `FR`/`FT`: `0`=VFO A, `1`=VFO B, `2`=Memory) |
| 32 | `P11` | 1 | Scan status (per `SC`, p. 25: `0`/`1`/`4`/`5`/`7`) |
| 33 | `P12` | 1 | Split (`0`=Simplex, `1`=Split) |
| 34 | `P13` | 1 | Tone (`0`=OFF, `1`=Tone, `2`=CTCSS, `3`=Cross Tone) |
| 35–36 | `P14` | 2 | Tone/CTCSS frequency index (`00`–`42`) |
| 37 | `P15` | 1 | Always `0` |
| 38 | Terminator | 1 | `;` |

### 2.3 VFO and Split

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `FR` | `FR;` | `FR` + `P1`(1) + `;` | `FR` + `P1`(1) + `;` | 590SG: `0`=VFO A, `1`=VFO B, `2`=Memory. 890S: `0`=VFO A, `1`=VFO B, `3`=Memory. | p. 13 | p. 34 | Memory code is `2` on 590SG vs `3` on 890S. |
| `FT` | `FT;` | `FT` + `P1`(1) + `;` | `FT` + `P1`(1) + `;` | 590SG: `0`=VFO A, `1`=VFO B (`2` invalid on set). 890S: `0`/`1` on set; `3`=Memory (answer only). | p. 13 | p. 35 | Memory answer code `3` on 890S; `2` vs `3` as in `FR`. |

### 2.4 Transmit

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `TX` | — (set-only) | `TX;` or `TX` + `P1`(1) + `;` | `TX` + `P1`(1) + `;` (only when `AI` ON) | `0`=SEND/PTT (default if `P1` omitted), `1`=DATA SEND, `2`=TX Tune. | p. 29 | p. 67 | Identical wire shape. |
| `RX` | — (set-only) | `RX;` | `RX;` (only when `AI` ON) | No parameters. | p. 24 | p. 59 | Identical wire shape. |

### 2.5 Front-End and Levels

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `PA` | `PA;` | `PA` + `P1`(1) + `;` | `PA`+`P1`(1)+`P2`(1)+`;` (590SG) / `PA`+`P1`(1)+`;` (890S) | 590SG: `P1` `0`=OFF/`1`=ON, `P2`=`0`. 890S: `P1` `0`=OFF/`1`=PRE1/`2`=PRE2. | p. 21 | p. 52 | 590SG has 2 digits (`P2` always `0`); 890S has 1 digit and 2 preamp levels. |
| `RA` | `RA;` | `RA`+`P1`(2)+`;` (590SG) / `RA`+`P1`(1)+`;` (890S) | `RA`+`P1`(2)+`P2`(2)+`;` (590SG) / `RA`+`P1`(1)+`;` (890S) | 590SG: `P1` `00`=OFF/`01`=ON, `P2`=`00`. 890S: `P1` `0`=OFF, `1`=6 dB, `2`=12 dB, `3`=18 dB. | p. 23 | p. 57 | 590SG is 2+2 digits boolean; 890S is 1-digit 4-step. |
| `RG` | `RG;` | `RG` + `P1`(3) + `;` | `RG` + `P1`(3) + `;` | `000`–`255` (step 1; 590SG clamps `>=256` to `255`). | p. 23 | p. 58 | Identical wire shape. |
| `AG` | `AG0;` (590SG) / `AG;` (890S) | `AG0`+`P2`(3)+`;` (590SG) / `AG`+`P1`(3)+`;` (890S) | `AG0`+`P2`(3)+`;` (590SG) / `AG`+`P1`(3)+`;` (890S) | `000`–`255` (`P1` always `0` on 590SG). | p. 4 | p. 4 | 590SG has leading `0` channel digit; 890S omits it. |
| `NB` / `NB1`,`NB2` | `NB;` (590SG) / `NB1;`,`NB2;` (890S) | `NB`+`P1`(1)+`;` / `NB1`+`P1`(1)+`;`, `NB2`+`P1`(1)+`;` | Same as set | 590SG: `0`=OFF, `1`=NB1, `2`=NB2. 890S: `NB1` and `NB2` each `0`=OFF/`1`=ON. | p. 20 | p. 50 | Single `NB` on 590SG vs separate `NB1`/`NB2` on 890S. |
| `NR` | `NR;` | `NR` + `P1`(1) + `;` | `NR` + `P1`(1) + `;` | `0`=OFF, `1`=NR1, `2`=NR2 (890S: NR2 invalid in FM). | p. 21 | p. 51 | Identical wire shape. |
| `PC` | `PC;` | `PC` + `P1`(3) + `;` | `PC` + `P1`(3) + `;` | HF/50 MHz: `005`–`100` W (`005`–`025` AM); 890S 70 MHz: `005`–`050` (`005`–`013` AM). 1 W or 5 W step depending on menu/Power Fine (rounds down to 5 W when coarse). | p. 22 | p. 54 | 890S adds 70 MHz band limits and TX limiter/Drive Out rules. |

### 2.6 Meters

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `SM` | `SM0;` (590SG) / `SM;` (890S) | — (read-only) | `SM0`+`P2`(4)+`;` (590SG) / `SM`+`P1`(4)+`;` (890S) | Dots: `0000`–`0030` (590SG) / `0000`–`0070` (890S). Reads S-meter on RX, power meter on TX. | p. 26 | p. 62 | 590SG has leading `0` and 0–30 dots; 890S omits `0` and uses 0–70 dots. |
| `RM` | `RM;` | `RM` + `P1`(1) + `;` (590SG) / `RM` + `P1`(1) + `P2`(1) + `;` (890S) | `RM` + `P1`(1) + `P2`(4) + `;` (1+4 digits) | 590SG: `P1` `1`=SWR, `2`=COMP, `3`=ALC (`0000`–`0030` dots; answers all 3). 890S: `P1` `1`..`6` (ALC/SWR/COMP/ID/VD/TEMP), `P2` `0`=no read/`1`=read (resets to `0` on power ON), `P3` `0000`–`0070` dots. | p. 24 | p. 58 | 1-digit set + 0–30 dots on 590SG vs 2-digit per-meter enable + 0–70 dots on 890S. |

### 2.7 Other

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `KS` | `KS;` | `KS` + `P1`(3) + `;` | `KS` + `P1`(3) + `;` | `004`–`060` WPM (step 1; 590SG clamps `<004`→`004`, `>060`→`060`). | p. 16 | p. 38 | Identical wire shape. |
| `TY` | — | — | — | Not in either guide. | Absent | Absent | Absent from both published guides. |

---

## 3. Common Wire Behaviour

- **Terminator and syntax**: Every command ends with `;` (`ts590sg.pdf` p. 3; `ts890s.pdf` p. 3). Commands are case-insensitive on input, with 2-letter names on TS-590SG (2–3 in overview text, p. 3) and 2–4 alphanumeric names on TS-890S (p. 3). ASCII control characters `0x00`–`0x1F` are ignored or cause `?;` (`ts590sg.pdf` p. 3).
- **Error replies**: `?;` indicates invalid syntax or a command rejected by current radio state; `E;` indicates a serial framing/overrun error; `O;` indicates a receive buffer overrun / incomplete processing (`ts590sg.pdf` p. 3; `ts890s.pdf` p. 3).
- **What a set answers**: Set commands return **no reply** when `AI` is OFF (`0`).
- **Auto Information (`AI`)**: When `AI` is `2` or `4`, state changes emit the corresponding answer frame automatically (`ts590sg.pdf` p. 3–4; `ts890s.pdf` p. 2, 4), except where a command explicitly disables auto-push (e.g. `SF;` on TS-890S, `ts890s.pdf` p. 60). `AI2;` resets to `AI0;` on power-off; `AI4;` persists across power cycles.
- **Power-off (`PS`)**: While powered off, `PS1;` wakes the radio. On TS-590SG `PS9;` (low-current off), waking requires disabling hardware flow control, sending dummy `;`, waiting `> 200 ms`, and sending `PS1;` within `2 s` (`ts590sg.pdf` p. 22). On TS-890S COM, waking requires dummy `;`, waiting `~100 ms`, then `PS1;`, which emits `PS3;` followed by `PS1;` regardless of `AI` (`ts890s.pdf` p. 55).
- **Timing statements**: Beyond the `PS` wake delays above, TS-590SG notes execution delays while turning the tuning knob rapidly and ignored input during keypad frequency entry (`ts590sg.pdf` p. 3); TS-890S notes a `10 s` TCP/IP idle disconnect on LAN (`ts890s.pdf` p. 2). Neither guide states per-command reply latencies.

---

## 4. Emulator Design

- **Reused components**:
  - `SimEngine`, `Capabilities`, `SimState`, `ReceiverState`, ops (`SetFrequency`, `SetMode`, `SetLevel`, `SetSwitch`, `SetSelector`, `SetPtt`, `SelectReceiver`, `SetSplit`, `SetMeter`), and explicit `Outcome` types (`Ok`, `Unsupported`, `OutOfRange`, `Refused`) from `rigplane_testkit/sim/engine/core.py:21-155, 211-300`.
  - `TcpEndpoint` (`rigplane_testkit/serial/endpoints.py:31`), `PtyEndpoint` / `pty_supported` (`rigplane_testkit/serial/endpoints.py:129, 26`), `_VanishController` (`rigplane_testkit/sim/serve.py:235`), and `RadioBackend` / `ServeStack` (`rigplane_testkit/sim/serve.py:209, 274`).
  - `YaesuCatSerialFake` framing/fault pattern (`rigplane_testkit/sim/adapters/yaesu_cat.py:276-450`): `;`-splitting, max-run overflow (`?;`), `silence()`, `usb_vanish()`, `usb_reappear()`, and `open_serial_connection()`.
  - Profile loader validation helpers (`rigplane_testkit/sim/profiles/loader.py:194-372`).
- **New components**:
  - `rigplane_testkit/sim/model/kenwood_cat.py`: `KenwoodCatModel` — a single data-driven engine-backed codec and dispatcher with **zero** model branches. All per-radio differences (`ID` code, mode table `MD`/`DA` vs `OM`, `AG`/`SM`/`PA`/`RA`/`RM`/`FW`/`SH`/`SL`/`FR`/`FT` widths and ranges, `IF;` presence) come from a `KenwoodModelSpec` dataclass loaded from TOML. Logs every command (tagging unrecognized verbs `UNKNOWN`) and never initiates TX (`TX` state changes only on explicit `TX;`/`RX;` commands).
  - `rigplane_testkit/sim/adapters/kenwood_cat.py`: `KenwoodCatSerialFake` — serial adapter on `TcpEndpoint`/`PtyEndpoint` adding configurable fault injection (slow reply latency, late delivery past timeout, silent drop, garbage/non-ASCII bytes).
  - `rigplane_testkit/sim/serve.py`: register `ts590sg` and `ts890s` backends.
- **Data format & file locations**:
  - Simulation profiles: `rigplane_testkit/sim/profiles/ts590sg.toml` and `ts890s.toml` (`schema = "rigplane-sim-profile/1"`).
  - Kenwood wire specs: `rigplane_testkit/sim/profiles/kenwood/ts590sg.toml` and `ts890s.toml`. Example excerpt:
    ```toml
    [identity]
    id = "023"
    has_if_status = true
    memory_vfo_code = "2"

    [modes]
    verb = "MD"
    data_verb = "DA"
    codes = { "1" = "LSB", "2" = "USB", "3" = "CW", "4" = "FM", "5" = "AM", "6" = "FSK", "7" = "CW-R", "9" = "FSK-R" }

    [levels.pc]
    width = 3
    min = 5
    max = 100
    am_max = 25
    step = 5

    [levels.ag]
    read_prefix = "AG0"
    set_prefix = "AG0"
    width = 3
    min = 0
    max = 255
    ```
- **Open question — `rigs/` auto-discovery**:
  - `src/rigplane/profiles/__init__.py:1365-1406` (`_ensure_loaded`) calls `discover_rigs()` (`src/rigplane/profiles/rig_loader.py:5169`), which auto-loads every `rigs/*.toml` into the product registry. Adding `rigs/ts590sg.toml` would make RigPlane advertise a radio it cannot natively drive.
  - **Recommendation**: Do **not** add Kenwood files to `rigs/`. Keep Kenwood capability and wire specs inside `rigplane_testkit/sim/profiles/kenwood/<model>.toml`, resolved directly by `rigplane_testkit/sim/profiles/loader.py` when `[transport.kenwood_cat]` is used (mirroring the `rig_path` bypass at `loader.py:210-217`).
- **Import-linter matrix (`docs/internals/sim-architecture.md:57-71`)**:
  - `model/kenwood_cat.py` and `adapters/kenwood_cat.py` must have **no** `rigplane` imports (same blank row as `yaesu_cat.py`). `sim-architecture.md` should add both modules to that zero-`rigplane`-import row.

---

## 5. Test Plan

- **(a) Per-verb conformance**: Hand-transcribed wire oracles (`tests/golden/wire_oracle/ts590sg.toml`, `ts890s.toml`) covering every verb in Section 2: read, set (confirming no reply when `AI0;`), answer widths, clamping/rounding (`PC`, `KS`, `RG`, `FW`), error `?;` on invalid syntax/state, `IF;` 38-char byte positions (including `P8` TX flag at char 29), and `AI2;`/`AI4;` push behaviour.
- **(b) Fault modes**: Dedicated adapter/model tests for `slow` (reply delayed within client timeout), `late` (reply delivered after client timeout), `silent` (no reply emitted), `unknown` (unknown verb logged as `UNKNOWN` and answered `?;`), and `garbage` (non-ASCII or >64-byte unterminated run answered `?;`).
- **(c) First observation run with real `rigctld`**: Start `KenwoodCatSerialFake` behind `TcpEndpoint`, point real `rigctld` (`-m 2037` for TS-590SG; TS-890S `-m` ID from `rigctld -l`) and `RigctldClientRadio` at it, run connect + polls + two mode changes, and dump the ordered frame log to confirm which verbs Hamlib actually emits (specifically verifying `FW`/`SH`/`SL`/`FL`).
- **(d) Pre-release write-safety check**:
  - **What counts as a "set" frame**: From client TCP connect to client disconnect, every `;`-terminated frame received by the emulator that carries a set payload (anything other than a pure read `<VERB>;` or `<VERB><target>;` with no value argument).
  - **Allowed set frames**: Zero set frames during connect, initial capability/mode reads (`+\dump_state`, `M ?`), polling, and disconnect. During the user-initiated mode-change case (`RigctldClientRadio.set_mode`), only the expected mode/passband set frame(s) (`MD...;` / `OM...;`, plus any expected filter-width verb) are allowed; all other set frames fail the check.
  - **Scenario**: Run for each Kenwood model: connect → idle polls → two radio-side mode changes (mutated directly on `SimEngine`, observed via Core) → one user-initiated mode change through Core → disconnect.
  - **MOR-6660 red-test proof**: Include a negative test that temporarily restores `rfpower_get=True` (inverting `src/rigplane/backends/rigctld_client/radio.py:2084-2088`) and asserts the release check fails red on the resulting unexpected `PC` set frame.
  - **Missing `rigctld` binary**: If `shutil.which("rigctld")` is `None`, the check must report `"not run"` (explicit `pytest.skip` / `NOT_RUN` gate status), **never** pass.
  - **Timing**: Use `VirtualClock` / `ManualClock` and `wait_until` / `await_until` from `rigplane.testing.timing` (`rigplane_testkit/README.md:10-16`); no `time.sleep` or `asyncio.sleep` (`realtime_guard` clean).

---

## 6. Gaps and Open Questions

1. **Defaults**: Neither guide states power-on defaults for most settings (`FA`, `FB`, `MD`/`OM`, `PC`, `AG`, `RG`, `KS`, etc.); simulator profiles will use explicit `[initial]` values.
2. **`TY;` verb**: Observed on the throwaway harness, but **absent** from both published guides; it will be logged as `UNKNOWN` and answered `?;` unless a future guide/recording documents it.
3. **TS-890S `IF;` absence**: `IF;` is absent from `ts890s.pdf`; it is **unverified** whether Hamlib's TS-890S backend still probes `IF;` and falls back on `?;` (to be answered by the observation run).
4. **Filter-width verbs**: `FW`, `SH`, `SL`, `FL` are **expected** from `RigctldClientRadio.set_mode` (`M <mode> <passband>`), to be confirmed by the observation run.
5. **TS-890S Hamlib `-m` model ID**: Not in the Kenwood guides; must be resolved via `rigctld -l` before the observation run.
6. **`AI` push set**: Both guides state `AI` pushes changes for commands that have an answer form (with explicit exceptions like `SF;`), but do not enumerate every edge case for `RM` or `SM` unsolicited pushes.

---

## 7. Build Steps After the Cut

Each step is one PR ($\le 10$ files, $\le 900$ product lines):

1. **PR 1 — Architecture doc, Kenwood TOML specs, and loader support**: Update `docs/internals/sim-architecture.md` import-linter table; add `rigplane_testkit/sim/profiles/kenwood/{ts590sg,ts890s}.toml` and `sim/profiles/{ts590sg,ts890s}.toml`; extend `sim/profiles/loader.py` for `kenwood_cat` without touching `rigs/`. *Done*: loader unit tests pass for both profiles and `rigplane.profiles` does not list Kenwood models.
2. **PR 2 — `KenwoodCatModel` and wire-oracle conformance tests**: Implement `rigplane_testkit/sim/model/kenwood_cat.py`, `tests/golden/wire_oracle/{ts590sg,ts890s}.toml`, and per-verb conformance tests. *Done*: all conformance tests pass against the hand-transcribed oracles with zero model branches in code.
3. **PR 3 — `KenwoodCatSerialFake`, fault modes, and `serve.py` wiring**: Implement `rigplane_testkit/sim/adapters/kenwood_cat.py`, wire `--radio ts590sg|ts890s` in `serve.py`, and add fault-mode tests (`slow`, `late`, `silent`, `unknown`, `garbage`). *Done*: `sim serve` starts both radios and all fault tests pass under `VirtualClock`/`wait_until`.
4. **PR 4 — Observation run & pre-release `rigctld` write-safety check**: Add the frame-log observation helper and the permanent pre-release check (including the MOR-6660 red-test and `rigctld`-missing `"not run"` behaviour). *Done*: check passes green on current `main`, turns red when `rfpower_get=True` is restored, and reports `"not run"` when `rigctld` is absent.

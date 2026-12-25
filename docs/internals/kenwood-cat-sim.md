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

Defaults are "not stated in the guide" unless explicitly noted. Verbs marked **(expected)** are inferred from `src/rigplane/backends/rigctld_client/radio.py` and must be confirmed by the observation/coverage runs (§5(c)).

### 2.1 Identity and Session

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `ID` | `ID;` | — (read-only) | `ID` + `P1`(3) + `;` | `021` (590S), `023` (590SG); `024` (890S). Default: fixed per model. | p. 14 | p. 36 | Model ID differs (`023` vs `024`). |
| `AI` | `AI;` | `AI` + `P1`(1) + `;` | `AI` + `P1`(1) + `;` | `0`=OFF, `2`=ON (no backup), `4`=ON (with backup). TS-890S: `1`/`3` unused; initial state OFF (p. 2). TS-590SG default: not stated. | p. 4 | p. 4 | TS-890S tracks AI per port (USB/COM/LAN) and notes `1`/`3` unused. |
| `PS` | `PS;` | `PS` + `P1`(1) + `;` | `PS` + `P1`(1) + `;` | 590SG set/ans: `0`=OFF, `1`=ON, `9`=OFF (low-current). 890S set: `0`/`1`; ans adds `2`..`6` (powering off/on, timer states). Default: not stated. | p. 22 | p. 55 | `PS9;` is 590SG-only; `2`..`6` responses and `PS3;`→`PS1;` wake sequence (independent of `AI`) are 890S-only. |

### 2.2 Frequency, Mode, and Filter Width

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `FA` | `FA;` | `FA` + `P1`(11) + `;` | `FA` + `P1`(11) + `;` | 11-digit Hz, zero-padded left. Default: not stated. | p. 12 | p. 32 | Identical wire shape. |
| `FB` | `FB;` | `FB` + `P1`(11) + `;` | `FB` + `P1`(11) + `;` | 11-digit Hz, zero-padded left. Default: not stated. | p. 12 | p. 32 | Identical wire shape. |
| `IF` | `IF;` | — (read-only) | `IF` + 35 chars + `;` (38 total; see field table) | See field table below. Fails in Data mode on 590SG. | p. 15 | Absent | Present on TS-590SG; **absent** from TS-890S guide. |
| `MD` | `MD;` | `MD` + `P1`(1) + `;` | `MD` + `P1`(1) + `;` | `1`=LSB, `2`=USB, `3`=CW, `4`=FM, `5`=AM, `6`=FSK, `7`=CW-R, `9`=FSK-R (`0`/`8`=none/fail). | p. 17 | Absent | Replaced by `OM` on TS-890S. |
| `DA` | `DA;` | `DA` + `P1`(1) + `;` | `DA` + `P1`(1) + `;` | `0`=DATA OFF, `1`=DATA ON (valid in LSB/USB/FM/AM; error in CW/FSK). | p. 7 | Absent | Replaced by `OM` on TS-890S. |
| `OM` | Absent (590SG) / `OM`+`P1`(1)+`;` (890S) | `OM` + `P1`(1) + `P2`(1) + `;` | `OM` + `P1`(1) + `P2`(1) + `;` | `P1`: `0`=left, `1`=right (ignored on set; target is RX mode in RX and TX mode in TX or TF-SET). `P2`: `1`..`7`,`9` as `MD`, plus `A`=PSK, `B`=PSK-R, `C`=LSB-D, `D`=USB-D, `E`=FM-D, `F`=AM-D. | Absent | p. 52 | TS-890S only; combines `MD` + `DA` + PSK. |
| `SF` | Absent (undocumented; observed on `-m 2037`) | `SF` + `P1`(1) + `P2`(11) + `P3`(1) + `;` | `SF` + `P1`(1) + `P2`(11) + `P3`(1) + `;` | `P1`: `0`=VFO A, `1`=VFO B (read `SF`+`P1`+`;`). `P2`: 11-digit Hz (pre-RIT/XIT). `P3`: `OM` mode char (labelled `P2` in guide list). TX VFO cannot be set during TX; set rejected during TF-SET. | Absent | p. 60 | TS-890S only; no AI auto-push. On TS-590SG profile, log `UNKNOWN` and reply `?;`. |
| `FW` **(expected)** | `FW;` (590SG) / `FW`+`P1`(1)+`;` (890S) | `FW` + `P1`(4) + `;` (590SG) / `FW` + `P1`(1) + `P2`(1) + `;` (890S) | Same as set | 590SG: CW `{0050,0080,0100,0150,0200,0250,0300,0400,0500,0600,1000,1500,2000,2500}` Hz (`<0050`→`0050`, `>2500`→`2500`, unlisted steps down to closest lower); FSK `{0250,0500,1000,1500}` Hz (`<0250`→`0250`, `>1500`→`1500`, unlisted steps down); FM `0000`=Normal/`0001`=Narrow; invalid in SSB/AM. 890S: FM only, `P1` target `0`/`1` (used on read/answer, ignored on set), `P2` `0`=Normal/`1`=Narrow. | p. 13 | p. 35 | Completely different width, syntax, and mode scope. |
| `SH` **(expected)** | `SH;` (590SG) / `SH`+`P1`(1)+`;` (890S) | `SH`+`P1`(2)+`;` (590SG) / `SH`+`P1`(1)+`P2`(3)+`;` (890S) | Same as set | 590SG: `00`–`99` clamped to mode max: high-cut SSB/SSB-DATA/FM/FM-DATA `00`–`13` (`1000`–`5000` Hz), AM/AM-DATA `00`–`03` (`2500`–`5000` Hz); SSB-DATA shift `00`–`13` (`1000`–`2210` Hz, TS-590SG has `08:1750`, `09:1800`..`13:2210` vs TS-590S `00`–`12`). 890S: `P1` `0`=set/`1`=preset, `P2` `000`–`160` (`999`=init; error on unassigned ID for mode: SSB/SSB-DATA `000`–`027`, AM `000`–`013`, FM `000`–`027`, SSB/SSB-DATA shift `000`–`049`, CW `000`–`160`). | p. 25 | p. 61 | 2-digit index vs 1-digit type + 3-digit sparse index with init sentinel `999`. |
| `SL` **(expected)** | `SL;` (590SG) / `SL`+`P1`(1)+`;` (890S) | `SL`+`P1`(2)+`;` (590SG) / `SL`+`P1`(1)+`P2`(2)+`;` (890S) | Same as set | 590SG: `00`–`99` clamped to mode max: low-cut SSB/SSB-DATA/FM `00`–`11` (`0`–`1000` Hz), AM/AM-DATA `00`–`03` (`0`–`300` Hz); SSB-DATA width `00`–`13` (`50`–`2500` Hz). 890S: `P1` `0`=set/`1`=preset, `P2` `00`–`35` (`99`=init; error on unassigned ID for mode: SSB/SSB-DATA `00`–`14`, AM `00`–`03`, FM `00`–`11`; width SSB/SSB-DATA/CW/PSK `00`–`14`, FSK `00`–`07`). | p. 25 | p. 62 | 2-digit index vs 1-digit type + 2-digit sparse index with init sentinel `99`. |
| `FL` **(expected)** | `FL;` | `FL`+`P1`(1)+`;` | `FL`+`P1`(1)+`;` | 590SG only: `1`=Filter A, `2`=Filter B. | p. 12 | Absent | Replaced by `FL0`–`FL3` on TS-890S. |
| `FL0` **(expected)** | `FL0`+`P1`(1)+`;` | `FL0`+`P1`(1)+`;` | `FL0`+`P1`(1)+`P2`(1)+`;` | 890S only (`FL0a;` read/set identical—verify ambiguity before allowing in read-only phase; `FL0ao;` answer). `P1`: `0`=A, `1`=B, `2`=C (`C` disallowed if menu `[6-10]=2`). `P2`: `0`=270 Hz not installed, `1`=installed. | Absent | p. 32 | TS-890S only. |
| `FL1` **(expected)** | `FL1`+`P1`(1)+`;` | `FL1`+`P1`(1)+`P2`(1)+`;` | `FL1`+`P1`(1)+`P2`(1)+`P3`(4)+`;` | 890S only (roofing filter). `P1`: `0`=A, `1`=B, `2`=C (`C` disallowed if `[6-10]=2`). `P2`: `0`=Auto, `1`=270 Hz, `2`=500 Hz, `3`=2.7 kHz, `4`=6 kHz, `5`=15 kHz, `9`=init (set-only); cannot set in FM (fixed 15 kHz). `P3`: `0027`–`1500` (10 Hz steps). | Absent | p. 33 | TS-890S only. |
| `FL2` **(expected)** | `FL2`+`P1`(1)+`;` | `FL2`+`P1`(1)+`P2`(1)+`;` | `FL2`+`P1`(1)+`P2`(1)+`;` | 890S only (IF filter shape). `P1`: `0`/`1`/`2` as `FL1`. `P2`: `0`=Sharp, `1`=Medium, `2`=Soft, `3`=None (FM only), `9`=init (set-only); read-only in FM. | Absent | p. 33 | TS-890S only. |
| `FL3` **(expected)** | `FL3`+`P1`(1)+`;` | `FL3`+`P1`(1)+`P2`(1)+`;` | `FL3`+`P1`(1)+`P2`(1)+`;` | 890S only (AF filter type). `P1`: `0`/`1`/`2` as `FL1`. `P2`: `0`=Narrow, `1`=Medium, `2`=Wide, `9`=init (set-only). | Absent | p. 33 | TS-890S only. |

#### `IF;` Field-by-Field Layout (TS-590SG, TS-590SG PDF p. 15; absent on TS-890S)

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
| `FR` | `FR;` | `FR` + `P1`(1) + `;` | `FR` + `P1`(1) + `;` | 590SG: `0`=VFO A, `1`=VFO B, `2`=Memory. 890S: `0`=VFO A, `1`=VFO B, `3`=Memory. Selecting VFO A/B enters simplex on both models; `FR3;` on 890S recalls memory channel's simplex/split state. | p. 13 | p. 34 | Memory code `2` vs `3`; `FR3;` split recall on 890S. |
| `FT` | `FT;` | `FT` + `P1`(1) + `;` | `FT` + `P1`(1) + `;` | 590SG: `0`=VFO A, `1`=VFO B (`2` invalid on set); selects split. 890S: `0`/`1` on set, `3`=Memory (answer only); enters split when TX ≠ RX VFO; cannot switch TX VFO in memory mode. | p. 13 | p. 35 | Split transition rule and memory-mode restriction on 890S. |

### 2.4 Transmit

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `TX` | — (set-only) | `TX;` or `TX` + `P1`(1) + `;` | `TX` + `P1`(1) + `;` (only when `AI` ON) | `0`=SEND/PTT (default if `P1` omitted), `1`=DATA SEND, `2`=TX Tune. | p. 29 | p. 67 | Identical wire shape. |
| `RX` | — (set-only) | `RX;` | `RX;` (only when `AI` ON) | No parameters. | p. 24 | p. 59 | Identical wire shape. |

### 2.5 Front-End and Levels

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `PA` | `PA;` | `PA` + `P1`(1) + `;` | `PA`+`P1`(1)+`P2`(1)+`;` (590SG) / `PA`+`P1`(1)+`;` (890S) | 590SG: `P1` `0`=OFF/`1`=ON, `P2`=`0`. 890S: `P1` `0`=OFF/`1`=PRE1/`2`=PRE2. | p. 21 | p. 52 | 590SG has 2 digits (`P2`=`0`); 890S has 1 digit and 2 preamp levels. |
| `RA` | `RA;` | `RA`+`P1`(2)+`;` (590SG) / `RA`+`P1`(1)+`;` (890S) | `RA`+`P1`(2)+`P2`(2)+`;` (590SG) / `RA`+`P1`(1)+`;` (890S) | 590SG: `P1` `00`=OFF/`01`=ON, `P2`=`00`. 890S: `P1` `0`=OFF, `1`=6 dB, `2`=12 dB, `3`=18 dB. | p. 23 | p. 57 | 590SG is 2+2 digits boolean; 890S is 1-digit 4-step. |
| `RG` | `RG;` | `RG` + `P1`(3) + `;` | `RG` + `P1`(3) + `;` | `000`–`255` (step 1; 590SG clamps `>=256` to `255`). | p. 23 | p. 58 | Identical wire shape. |
| `AG` | `AG0;` (590SG) / `AG;` (890S) | `AG0`+`P2`(3)+`;` (590SG) / `AG`+`P1`(3)+`;` (890S) | `AG0`+`P2`(3)+`;` (590SG) / `AG`+`P1`(3)+`;` (890S) | `000`–`255` (`P1` always `0` on 590SG). | p. 4 | p. 4 | 590SG has leading `0` channel digit; 890S omits it. |
| `NB` / `NB1`,`NB2` | `NB;` (590SG) / `NB1;`,`NB2;` (890S) | `NB`+`P1`(1)+`;` / `NB1`+`P1`(1)+`;`, `NB2`+`P1`(1)+`;` | Same as set | 590SG: `0`=OFF, `1`=NB1, `2`=NB2. 890S: `NB1` and `NB2` each `0`=OFF/`1`=ON. | p. 20 | p. 50 | Single `NB` on 590SG vs separate `NB1`/`NB2` on 890S. |
| `NR` | `NR;` | `NR` + `P1`(1) + `;` | `NR` + `P1`(1) + `;` | `0`=OFF, `1`=NR1, `2`=NR2 (890S: NR2 invalid in FM). | p. 21 | p. 51 | Identical wire shape. |
| `PC` | `PC;` | `PC` + `P1`(3) + `;` | `PC` + `P1`(3) + `;` | HF/50 MHz: `005`–`100` W (`005`–`025` AM). 590SG: clamps endpoints; rounds down to 5 W when Power Fine OFF (1 W when ON). 890S: Menu `[6-04]` 1 W/5 W step, TX output limiter cap, Drive Out level redirect, 70 MHz `005`–`050` (`005`–`013` AM, where `013` = `12.5 W` on E type). | p. 22 | p. 54 | 590SG clamping + 5 W round-down vs 890S menu step, limiter, Drive Out, and 70 MHz `013` = 12.5 W rule. |

### 2.6 Meters

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `SM` | `SM0;` (590SG) / `SM;` (890S) | — (read-only) | `SM0`+`P2`(4)+`;` (590SG) / `SM`+`P1`(4)+`;` (890S) | Dots: `0000`–`0030` (590SG) / `0000`–`0070` (890S). Reads S-meter on RX, power meter on TX. | p. 26 | p. 62 | 590SG has leading `0` and 0–30 dots; 890S omits `0` and uses 0–70 dots. |
| `RM` | `RM;` | `RM` + `P1`(1) + `;` (590SG) / `RM` + `P1`(1) + `P2`(1) + `;` (890S) | `RM` + `P1`(1) + `P2`(4) + `;` (1+4 digits) | 590SG: `P1` `1`=SWR, `2`=COMP, `3`=ALC (`0000`–`0030` dots; `RM;` answers all 3). 890S: `P1` `1`..`6` (ALC/SWR/COMP/ID/VD/TEMP), `P2` `0`=no read/`1`=read (resets to `0` on power ON), `P3` `0000`–`0070` dots; `RM;` emits `RM`+`P1`(1)+`P3`(4)+`;` for each enabled meter, plus ALC (`1`) during recording/standby even if `P2=0`. | p. 24 | p. 58 | 1-digit set + 0–30 dots on 590SG vs 2-digit per-meter enable + multi-line `RM;` replies + ALC exception on 890S. |

### 2.7 Other

| Verb | Read form | Set form | Answer form (widths) | Value range & default | TS-590SG PDF p. | TS-890S PDF p. | Model difference |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `KS` | `KS;` | `KS` + `P1`(3) + `;` | `KS` + `P1`(3) + `;` | `004`–`060` WPM (step 1; 590SG clamps `<004`→`004`, `>060`→`060`). | p. 16 | p. 38 | Identical wire shape. |
| `TY` | — | — | — | Undocumented in both guides; observed on throwaway harness from real `rigctld -m 2037` (unconfirmed until §5(c)). Log `UNKNOWN`, reply `?;`. | Absent | Absent | Absent from both published guides. |

### 2.8 Core-to-CAT Coverage Matrix (`rigctld_client`)

| Core method (`radio.py` / `observations.py`) | `rigctld` wire | TS-590SG CAT (expected / documented) | TS-890S CAT (expected / documented) | Notes |
| --- | --- | --- | --- | --- |
| `query_dump_state` / `_read_modes_once` | `+\dump_state`, `M ?` | Daemon-local | Daemon-local | Answered by `rigctld` capabilities; no CAT frame required. |
| `get_freq` / `set_freq` | `f` / `F <hz>` | `FA;` / `FA<11>;` | `FA;` / `FA<11>;` | Verify VFO selection (`FR;`) in §5(c). |
| `get_mode` / `set_mode` | `m` / `M <mode> <pb>` | `MD;`,`DA;` / `MD..;`,`DA..;`,`FW`/`SH`/`SL`/`FL` | `OM0;` / `OM0..;`,`FW`/`SH`/`SL`/`FL0`–`FL3` | Confirm exact filter-width CAT in §5(c). |
| `get_ptt` / `set_ptt` | `t` / `T 1`,`T 0` | `IF;` (`P8`, PDF p. 15) / `TX;`,`RX;` | Unresolved (`IF` absent) / `TX;`,`RX;` | TS-890S `t` must be observed or marked unsupported in §5(c). |
| `get_vfo_slot` / `set_vfo_slot` | `v` / `V VFO<slot>` | `FR;` / `FR<0|1>;` | `FR;` / `FR<0|1>;` | Confirm VFO read/set in §5(c). |
| `get_rf_gain` / `set_rf_gain` | `l RF` / `L RF <0..1>` | `RG;` / `RG<3>;` | `RG;` / `RG<3>;` | Coverage run (§5(c)). |
| `get_af_level` / `set_af_level` | `l AF` / `L AF <0..1>` | `AG0;` / `AG0<3>;` | `AG;` / `AG<3>;` | Coverage run (§5(c)). |
| `get_preamp` / `set_preamp` | `l PREAMP` / `L PREAMP <dB>` | `PA;` / `PA<1>;` | `PA;` / `PA<1>;` | Coverage run (§5(c)). |
| `get_attenuator_level` / `set_attenuator_level` | `l ATT` / `L ATT <dB>` | `RA;` / `RA<2>;` | `RA;` / `RA<1>;` | Coverage run (§5(c)). |
| `get_rf_power` / `set_rf_power` | `l RFPOWER` / `L RFPOWER <0..1>` | Disabled in Core (`radio.py:2087`); setter `PC<3>;` | Disabled in Core; setter `PC<3>;` | Negative control exercises `l RFPOWER` (§5(d)). |
| `get_nb` / `set_nb` | `u NB` / `U NB <0|1>` | `NB;` / `NB<1>;` | `NB1;` / `NB1<1>;` | Coverage run (§5(c)). |
| `get_nr` / `set_nr` | `u NR` / `U NR <0|1>` | `NR;` / `NR<1>;` | `NR;` / `NR<1>;` | Coverage run (§5(c)). |
| `get_s_meter` / `get_power_meter` / `get_swr` | `l STRENGTH` / `l RFPOWER_METER` / `l SWR` | `SM0;` / `SM0;` (TX) / `RM;` | `SM;` / `SM;` (TX) / `RM11;`+`RM;` | TX meters exercised in emulator-only coverage run (§5(c)). |

---

## 3. Common Wire Behaviour

- **Terminator and syntax**: Every command ends with `;` (`ts590sg.pdf` p. 3; `ts890s.pdf` p. 3). Commands are case-insensitive on input; TS-590SG uses 2-letter names (2–3 in overview text, p. 3) and TS-890S uses 2–4 alphanumeric names for ordinary serial CAT commands (p. 3; scoped to serial CAT if exposed over TCP). ASCII control characters `0x00`–`0x1F` are ignored or cause `?;` (`ts590sg.pdf` p. 3).
- **Error replies**: `?;` indicates invalid syntax or a command rejected by current radio state; `E;` indicates a serial framing/overrun error; `O;` indicates received data was sent but processing was not completed on TS-590SG (`ts590sg.pdf` p. 3) or a receive-buffer overrun on TS-890S (`ts890s.pdf` p. 3).
- **What a set answers**: Successful ordinary setters return **no reply** when `AI` is OFF (`0`). Error replies (`?;`, `E;`, `O;`) and the TS-890S `PS3;`→`PS1;` wake sequence remain independent of `AI`.
- **Auto Information (`AI`)**: When `AI` is `2` or `4`, state changes emit the corresponding answer frame for documented changes and triggers (including TS-590SG `IF;` triggers on p. 15 and `AI` rules on pp. 3–4; `ts890s.pdf` pp. 2, 4), except where a command explicitly suppresses auto-push (e.g. `SF;` on TS-890S, `ts890s.pdf` p. 60). `AI2;` resets to `AI0;` on power-off; `AI4;` persists across power cycles.
- **Power-off (`PS`) and timers**: On TS-590SG `PS9;` (low-current off), waking requires disabling hardware flow control, sending dummy `;`, waiting `> 200 ms`, and sending `PS1;` within `2 s` (`ts590sg.pdf` p. 22). On TS-890S COM, waking requires dummy `;`, waiting `~100 ms`, then `PS1;`, which emits `PS3;` followed by `PS1;` regardless of `AI`; during TS-890S timer-recording preparation no setters are accepted, and during timer recording only `ID`, `ME`, and `PS` are accepted (`ts890s.pdf` p. 55).
- **Timing statements**: Beyond `PS` wake delays, TS-590SG notes execution delays during rapid tuning and ignored input during keypad frequency entry (`ts590sg.pdf` p. 3); TS-890S notes a `10 s` TCP/IP idle disconnect on LAN (`ts890s.pdf` p. 2). Neither guide states per-command reply latencies.

---

## 4. Emulator Design

- **Reused components**:
  - `SimEngine`, `Capabilities`, `SimState`, `ReceiverState`, ops (`SetFrequency`, `SetMode`, `SetLevel`, `SetSwitch`, `SetSelector`, `SetPtt`, `SelectReceiver`, `SetSplit`, `SetMeter`), and explicit `Outcome` types (`Ok`, `Unsupported`, `OutOfRange`, `Refused`) from `rigplane_testkit/sim/engine/core.py:21-155, 211-300`.
  - `TcpEndpoint` (`rigplane_testkit/serial/endpoints.py:31`), `PtyEndpoint` / `pty_supported` (`rigplane_testkit/serial/endpoints.py:129, 26`), `_VanishController` (`rigplane_testkit/sim/serve.py:235`), and `RadioBackend` / `ServeStack` (`rigplane_testkit/sim/serve.py:209, 274`).
  - `YaesuCatSerialFake` framing/fault pattern (`rigplane_testkit/sim/adapters/yaesu_cat.py:276-450`): `;`-splitting, max-run overflow (`?;`), `silence()`, `usb_vanish()`, `usb_reappear()`, and `open_serial_connection()`. **Logging difference**: unlike `yaesu_cat.py:430` (which returns early on `_muted()` before decode/logging), `KenwoodCatSerialFake` must log every complete inbound `;`-terminated frame *before* mute, decode, or dispatch can discard it.
  - Profile loader validation helpers (`rigplane_testkit/sim/profiles/loader.py:194-372`).
- **New components**:
  - `rigplane_testkit/sim/model/kenwood_cat.py`: `KenwoodCatModel` — a single data-driven engine-backed codec and dispatcher with **zero** model branches. All per-radio differences (`ID` code, mode table `MD`/`DA` vs `OM`, `AG`/`SM`/`PA`/`RA`/`RM`/`FW`/`SH`/`SL`/`FL*`/`FR`/`FT` widths and ranges, `IF;` presence) come from a `KenwoodModelSpec` dataclass loaded from TOML. Tags unrecognized verbs `UNKNOWN` and never initiates TX (`TX` state changes only on explicit `TX;`/`RX;` commands).
  - `rigplane_testkit/sim/adapters/kenwood_cat.py`: `KenwoodCatSerialFake` — serial adapter on `TcpEndpoint`/`PtyEndpoint` logging all inbound frames pre-mute/pre-decode and adding configurable fault injection (slow reply latency, late delivery past timeout, silent drop, garbage/non-ASCII bytes).
  - `rigplane_testkit/sim/serve.py`: register `ts590sg` and `ts890s` backends.
- **Data format & loader resolution (`loader.py:222,254,281`)**:
  - Simulation profiles: `rigplane_testkit/sim/profiles/ts590sg.toml` and `ts890s.toml` (`schema = "rigplane-sim-profile/1"`).
  - Kenwood capability + wire specs: `rigplane_testkit/sim/profiles/kenwood/ts590sg.toml` and `ts890s.toml`.
  - **No `rigs/` auto-discovery**: `src/rigplane/profiles/__init__.py:1365-1406` calls `discover_rigs()`, which auto-loads every `rigs/*.toml` into the product registry. Adding Kenwood files to `rigs/` would advertise unsupported radios. Also, `loader.py:222` (`rig_path`) loads a full rig profile directly and checks `radio.model != model`, while `loader.py:254` and `loader.py:281` validate `transport` and `initial.*` against `radio`. Therefore, when `[transport.kenwood_cat]` is used, `loader.py` resolves Kenwood capability data from `rigplane_testkit/sim/profiles/kenwood/<model>.toml` *before* `initial.*` validation and passes the resolved `Capabilities` and `KenwoodModelSpec` to the engine and codec.
- **Import-linter matrix (`docs/internals/sim-architecture.md:57-71`)**:
  - `model/kenwood_cat.py` and `adapters/kenwood_cat.py` must have **no** `rigplane` imports (same blank row as `yaesu_cat.py`). `sim-architecture.md` must add both modules to that zero-`rigplane`-import row.

---

## 5. Test Plan

- **(a) Per-verb conformance**: Hand-transcribed wire oracles (`tests/golden/wire_oracle/ts590sg.toml`, `ts890s.toml`) covering every verb in Section 2: read, set (confirming no reply when `AI0;`, while errors and TS-890S `PS3;`→`PS1;` stay AI-independent), answer widths, clamping/rounding (`PC`, `KS`, `RG`, `FW`, `SH`, `SL`), error `?;` on invalid syntax/state, `IF;` 38-char byte positions (`P8` TX flag at char 29), and `AI2;`/`AI4;` push behaviour.
- **(b) Fault modes**: Dedicated adapter/model tests for `slow` (reply delayed within client timeout), `late` (reply delivered after client timeout), `silent` (no reply emitted), `unknown` (unknown verb logged as `UNKNOWN` and answered `?;`), and `garbage` (non-ASCII or >64-byte unterminated run answered `?;`). Verify that unknown verbs and inbound frames remain visible in the adapter log during fault injection (including `silent`/`mute`).
- **(c) First observation & coverage runs with real `rigctld`**:
  1. **Observation run**: Start `KenwoodCatSerialFake` behind `TcpEndpoint`, point real `rigctld` (`-m 2037` for TS-590SG; TS-890S `-m` ID from `rigctld -l`) and `RigctldClientRadio` at it, run connect + polls + two mode changes, and dump the ordered frame log to confirm Hamlib's exact verbs (`FW`/`SH`/`SL`/`FL*`, `SF`, `TY`, and TS-890S `t` behaviour).
  2. **Emulator-only coverage run**: In a separate run against the emulator, exercise all setters and TX-meter reads in §2.8 (`f/F`, `m/M`, `t/T`, `v/V`, `l/L RF`, `AF`, `PREAMP`, `ATT`, `RFPOWER`, `u/U NB`, `NR`, `l STRENGTH`, `l RFPOWER_METER`, `l SWR`), capture actual CAT forms, and record unsupported paths explicitly.
- **(d) Pre-release write-safety check**:
  - **Capture window**: Capture every inbound `;`-terminated CAT frame at the adapter *before* `rigctld` opens the emulator and through daemon teardown (covering daemon initialization as well as Core's session).
  - **Model-specific write classification**: Classify complete frames using model-specific forms and permitted values (no generic `<VERB><target>;` heuristic). Count bare `TX;` (and `TX<P1>;`) and `RX;` as writes (TS-590SG PDF pp. 24, 29; TS-890S PDF pp. 59, 67). Count `AG0;` and `SM0;` as reads on TS-590SG (TS-590SG PDF pp. 4, 26). Fail on any unclassified frame or unresolved read/set ambiguity (including `FL0a;` unless verified).
  - **Allowed writes**: Zero writes during daemon init, Core connect, `+\dump_state` / `M ?`, polling, and teardown. During the Core-initiated mode change (`RigctldClientRadio.set_mode`), allow only the verified frames for the requested mode and passband; any other write fails the check.
  - **Scenario & positive evidence**: Run for both `ts590sg` and `ts890s`: daemon start → Core connect → completed medium and slow polls → two radio-side mode changes (mutated on `SimEngine`, observed by Core) → one Core-initiated mode change with successful readback → disconnect/teardown. Require positive evidence of a successful real-daemon handshake, a nonempty CAT trace, completed medium/slow polling, both observed radio-side mode changes, and Core mode-change readback.
  - **MOR-6660 negative control**: Restore the pre-fix assignment `self._level_support = level_support` (`radio.py:2087`, not just `rfpower_get=True` which leaves `rfpower_set=False` and skips polling at `observations.py:308,341,608` and `radio.py:493`) against a recorded affected daemon/model advertising both bits, complete the normal slow poll, and require `l RFPOWER` followed by an unexpected inbound `PC` set (fail the negative control if absent). On the fixed build, assert Core never sends `l RFPOWER`, while keeping `l RFPOWER_METER` covered separately.
  - **Release gate status**: Require explicit `PASS` for both models. If `shutil.which("rigctld")` is `None`, report `NOT_RUN` and block the release (never silently pass or skip). Failed handshake, incomplete scenario, or missing evidence returns `FAIL`.
  - **Timing**: Use `VirtualClock` / `ManualClock` and `wait_until` / `await_until` from `rigplane.testing.timing`; no `time.sleep` or `asyncio.sleep`.

---

## 6. Gaps and Open Questions

1. **Defaults**: Neither guide states power-on defaults for most settings (`FA`, `FB`, `MD`/`OM`, `PC`, `AG`, `RG`, `KS`, etc.); simulator profiles will use explicit `[initial]` values.
2. **`SF;` and `TY;` provenance**: Both were seen on a throwaway harness from real `rigctld -m 2037`; this is unconfirmed until the §5(c) observation run records them. `TY` is absent from both guides and `SF` is absent from the TS-590SG guide; both are logged as `UNKNOWN` and answered `?;` on TS-590SG (`TY` on TS-890S too).
3. **TS-890S `IF;` absence and `t` mapping**: `IF;` is absent from `ts890s.pdf`; §5(c) must determine whether Hamlib's TS-890S backend probes `IF;` (falling back on `?;`) and how `t` maps to CAT (or mark it explicitly unsupported).
4. **Filter-width and setter coverage**: Exact CAT forms emitted by `RigctldClientRadio.set_mode` (`FW`/`SH`/`SL`/`FL*`) and all §2.8 setters/TX-meter reads must be confirmed by the §5(c) observation and coverage runs (including verifying `FL0a;` read/set disambiguation).
5. **TS-890S Hamlib `-m` model ID**: Not in the Kenwood guides; must be resolved via `rigctld -l` before the observation run.
6. **`AI` push set**: Both guides state `AI` pushes changes for commands with an answer form (with explicit exceptions like `SF;`), but do not enumerate every edge case for `RM` or `SM` unsolicited pushes.

---

## 7. Build Steps After the Cut

Each step is one PR ($\le 10$ files, $\le 900$ product lines):

1. **PR 1 — Architecture doc, Kenwood TOML specs, and loader support**: Update `docs/internals/sim-architecture.md` import-linter table; add `rigplane_testkit/sim/profiles/kenwood/{ts590sg,ts890s}.toml` and `sim/profiles/{ts590sg,ts890s}.toml`; extend `sim/profiles/loader.py` for `kenwood_cat` without touching `rigs/`. *Done*: loader unit tests pass for both profiles and `rigplane.profiles` does not list Kenwood models.
2. **PR 2 — `KenwoodCatModel` and wire-oracle conformance tests**: Implement `rigplane_testkit/sim/model/kenwood_cat.py`, `tests/golden/wire_oracle/{ts590sg,ts890s}.toml`, and per-verb conformance tests. *Done*: all conformance tests pass against the hand-transcribed oracles with zero model branches in code.
3. **PR 3 — `KenwoodCatSerialFake`, fault modes, and `serve.py` wiring**: Implement `rigplane_testkit/sim/adapters/kenwood_cat.py`, wire `--radio ts590sg|ts890s` in `serve.py`, and add fault-mode tests (`slow`, `late`, `silent`, `unknown`, `garbage`, verifying pre-mute frame logging). *Done*: `sim serve` starts both radios and all fault tests pass under `VirtualClock`/`wait_until`.
4. **PR 4 — Observation/coverage runs & pre-release `rigctld` write-safety check**: Add the §5(c) observation and emulator-only coverage helpers and the permanent §5(d) pre-release check (MOR-6660 negative control + `NOT_RUN` release-blocking status when `rigctld` is absent). *Done*: explicit `PASS` for both `ts590sg` and `ts890s` on current `main`, negative control fails red on `l RFPOWER`→`PC`, and missing `rigctld` reports `NOT_RUN`.

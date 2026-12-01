---
description: Add a native radio profile to RigPlane, and understand when long-tail CAT support should route through the Hamlib-backed provider path instead.
---

# Adding a New Radio (Rig Profiles)

## Overview

rigplane uses **TOML rig files** to define native radio capabilities, protocol
type, CI-V/CAT commands, and hardware parameters. For radios that share an
existing native provider, adding a model is often a profile change. For
long-tail serial CAT radios, prefer the Hamlib-backed provider direction unless
RigPlane can deliver meaningfully richer control, audio, discovery, or
diagnostics through a native provider.

Rig files live in `rigs/`. Reference files:

- `rigs/ic7610.toml` — IC-7610 (dual receiver, LAN, CI-V, full feature set)
- `rigs/ic7300.toml` — IC-7300 (single receiver, USB serial, CI-V)
- `rigs/ftx1.toml` — Yaesu FTX-1 (Yaesu CAT protocol, dual RX)
- `rigs/x6100.toml` — Xiegu X6100 (CI-V, IC-705 compatible subset, QRP)
- `rigs/x6200.toml` — Xiegu X6200 (CI-V subset, shares `0xA4` with IC-705)
- `rigs/tx500.toml` — Lab599 TX-500 (Kenwood CAT protocol, QRP)

## Quick Start

Work in your own git checkout of this repository, and always copy to a
**new file name for your new model** — never onto a file that already
exists in `rigs/`. Every name already there is a shipped profile; for
example `rigs/ic9700.toml` is the shipped IC-9700 profile, and copying
another profile onto it would silently destroy it. Check first
(`ls rigs/`) and pick a name that is not listed.

```bash
# 1. Copy the closest reference rig file to a NEW name for YOUR model.
#    The target names below are examples of models that do not ship yet;
#    use your own model's name, and stop if that file already exists.
cp -n rigs/ic7610.toml rigs/ic9100.toml   # for Icom CI-V (example target)
cp -n rigs/tx500.toml rigs/ts890s.toml    # for Kenwood CAT (example target)
cp -n rigs/ftx1.toml rigs/ft710.toml      # for Yaesu CAT (example target)

# 2. Edit [radio] and [protocol] sections in YOUR new file: give it a
#    unique [radio].id and [radio].model for the new radio. The loader
#    keys profiles by that model name, so a copy that still claims the
#    donor's model does not add a new radio.
# 3. Update [capabilities] to match your radio
# 4. Update [commands]: wire bytes for CI-V radios, `{ cat = { read/write/parse } }`
#    CAT bindings for Kenwood/Yaesu CAT (see rigs/tx500.toml and rigs/ftx1.toml)
# 5. Add [controls], [meters], [[rules]] as needed
# 6. Run the loader tests
uv run pytest tests/test_rig_loader.py tests/test_rig_multi_vendor.py -v
```

There is no separate user profile folder: the loader reads rig files only
from the one `rigs/` directory that belongs to the code — `rigs/` at the
root of a source checkout, or the `rigs/` directory bundled inside the
installed `rigplane` package. So a custom profile takes effect only when
its file sits in that directory of the checkout or installation you
actually run, under its own new file name and with its own
`[radio].id`/`[radio].model`. Editing a shipped file in place is not a
supported way to customize a radio: the next update or `git checkout`
restores it. Keep your work as a new file in your checkout instead.

## Native Profile Protocols

| Protocol | Type string | Examples | Description |
|----------|------------|----------|-------------|
| Icom CI-V | `"civ"` | IC-7610, IC-7300, Xiegu X6100/X6200 | Binary CI-V frames |
| Kenwood CAT | `"kenwood_cat"` | Lab599 TX-500 | Text `"CMD params;"` |
| Yaesu CAT | `"yaesu_cat"` | Yaesu FTX-1 | Yaesu text protocol |

```toml
[protocol]
type = "civ"  # or "kenwood_cat" or "yaesu_cat"
```

For CI-V radios, set `[radio].civ_addr`: the loader does not require it and
defaults a missing address to 0. For Kenwood/Yaesu, omit it.
Do not assume a CI-V address uniquely identifies a model: Xiegu X6200 and
Icom IC-705 both use `0xA4` by default, so discovery and profile selection must
also consider model evidence such as hardware IDs and the resolved rig profile.

Hamlib-backed support is a provider path, not just another TOML dialect. It
should use Hamlib model metadata, safe read-only probing, and RigPlane's
capability normalization instead of leaking Hamlib model IDs or command names to
upper layers.

## TOML Schema Reference

The sections below provide complete field documentation.

## Section-by-Section Walkthrough

### `[radio]` — Model Identity

```toml
[radio]
id = "icom_ic9700"        # unique snake_case ID
model = "IC-9700"         # human-readable, used in UI and logs
civ_addr = 0xA2           # CI-V address (required for civ, omit for others)
receiver_count = 2        # 1 or 2 independent receivers
has_lan = true            # Ethernet port built-in?
has_wifi = false          # WiFi built-in?
default_baud = 115200     # optional: default serial baud rate
```

`id` must be globally unique. Convention: `<vendor>_<model_lower>` (e.g. `icom_ic7300`,
`yaesu_ftx1`, `lab599_tx500`).

### `[protocol]` — Communication Protocol

```toml
[protocol]
type = "civ"       # "civ" | "kenwood_cat" | "yaesu_cat"
address = 0xA2     # optional: override civ_addr for protocol
baud = 115200      # optional: protocol-specific baud rate
```

Omit this section entirely for CI-V radios — defaults to `type = "civ"`.

### `[capabilities]` — Feature Flags

```toml
[capabilities]
features = [
    "audio",      # RX/TX audio streaming
    "scope",      # spectrum scope
    "dual_rx",    # dual independent receivers
    "meters",     # S-meter, SWR, ALC, etc.
    "tx",         # transmit capability
    "attenuator", # ATT control
    "preamp",     # preamplifier
    # ... see _schema.md for full list
]
rf_sql_control_model = "combined"  # optional; default "separate"
```

The capability list controls Web UI guards — features not listed are hidden.

`rf_sql_control_model` declares whether RF gain and squelch are two
independent controls (`"separate"`, the default — most radios) or one
physical concentric knob (`"combined"` — e.g. IC-7300: hard left = RF
min/SQL min, center = RF max/SQL min, hard right = SQL max/RF max). The Web
UI renders whichever model the profile declares; only set `"combined"` when
the radio's manual or a CAT audit in `docs/validation/cat-audits/` confirms
the physical layout — it is a hardware-layout fact, not something CI-V
command support implies.

### `[controls]` — UI Control Styles (new)

Defines **how** controls render in the UI. Each sub-table corresponds to a capability:

```toml
[controls.attenuator]
style = "stepped"          # IC-7610: 16 discrete steps with stepper UI

[controls.nb]
style = "toggle_and_level" # IC-7610: separate ON/OFF + level slider
```

Styles:
- `toggle` — ON/OFF (IC-7300 ATT, X6100 ATT)
- `stepped` — Discrete steps with \[−\]\[dropdown\]\[+\] (IC-7610 ATT)
- `selector` — Dropdown/selector (FTX-1 ATT: named OFF/ON levels)
- `toggle_and_level` — Separate toggle + slider (IC-7610 NB/NR)
- `level_is_toggle` — 0=OFF, >0=level (FTX-1 NB/NR)

### `[meters]` — Calibration Tables (new)

Non-linear raw→actual calibration for meters. The frontend interpolates between points:

```toml
[meters.s_meter]
redline_raw = 130   # where the red zone starts

[[meters.s_meter.calibration]]
raw = 0
actual = -54.0
label = "S0"

[[meters.s_meter.calibration]]
raw = 130
actual = 0.0
label = "S9"
```

### `[[rules]]` — Constraint Rules (new)

Defines how capabilities interact (mutual exclusion, dependencies):

```toml
[[rules]]
kind = "mutex"
fields = ["attenuator", "preamp"]

[[rules]]
kind = "disables"
when_active = "digisel"
disables = ["preamp"]
reason = "DIGI-SEL overrides preamp"
```

Rule kinds: `mutex`, `disables`, `requires`, `value_limit`.

### `[vfo]` — VFO Scheme

Four schemes supported:

| Scheme | Receivers | VFOs | Example |
|--------|----------|------|---------|
| `main_sub` | 2 | 2 | IC-7610 |
| `ab` | 1 | 2 | IC-7300, X6100, TX-500 |
| `ab_shared` | 2 | 1 | FTX-1 |
| `single` | 1 | 1 | Simple QRP rigs |

```toml
[vfo]
scheme = "main_sub"
main_select = [0xD0]
sub_select = [0xD1]
swap = [0xB0]
equal = [0xB1]
```

### `[commands]` — Wire Bytes

Required for CI-V radios. Kenwood/Yaesu CAT profiles declare CAT command
bindings in the same table instead of leaving it empty:

```toml
[commands]
get_freq = [0x03]
set_freq = [0x05]
get_af_level = [0x14, 0x01]
# ... full list in ic7610.toml

[commands.overrides]
# Model-specific differences
```

```toml
# TX-500 CAT binding (rigs/tx500.toml)
[commands]
get_freq = { cat = { read = "FA;", parse = "FA{freq:011d};" } }
set_freq = { cat = { write = "FA{freq:011d};" } }
```

The FTX-1 uses nine digits (`rigs/ftx1.toml`):

```toml
[commands]
get_freq = { cat = { read = "FA;", parse = "FA{freq:09d};" } }
set_freq = { cat = { write = "FA{freq:09d};" } }
```

CAT bindings use `{ cat = { read/write/parse } }` entries, not CI-V bytes.

### Other Sections

See the full schema for: `[attenuator]`, `[preamp]`, `[agc]`, `[spectrum]`,
`[[freq_ranges.ranges]]`, `[cmd29]`, `[antenna]`, `[apf]`, `[notch]`,
`[ssb_tx_bw]`, `[break_in]`, `[rit]`, `[cw]`, `[nb]`, `[power]`.

## Testing Your Rig File

```bash
# Basic load + validation
uv run python -c "
from pathlib import Path
from rigplane.rig_loader import load_rig
cfg = load_rig(Path('rigs/ic9100.toml'))  # path to YOUR new file
print(cfg.model, cfg.protocol_type, cfg.receiver_count)
print('capabilities:', cfg.capabilities)
print('controls:', cfg.controls)
print('rules:', cfg.rules)
"

# Full test suite
uv run pytest tests/ -x -q

# Multi-vendor specific tests
uv run pytest tests/test_rig_multi_vendor.py -v
```

## Common Mistakes

| Mistake | Error message |
|---------|--------------|
| Missing `[capabilities].features` | `features must not be empty` |
| Unknown capability | `unknown capability 'xyz'. Known: [...]` |
| Invalid VFO scheme | `scheme must be one of {'ab', 'main_sub', 'ab_shared', 'single'}` |
| Invalid protocol type | `type must be one of {'civ', 'kenwood_cat', 'yaesu_cat'}` |
| Invalid control style | `style must be one of {'toggle', 'stepped', ...}` |
| Invalid rule kind | `kind must be one of {'mutex', 'disables', ...}` |
| CI-V addr missing for CI-V radio | Parser defaults to 0 — may cause runtime errors |

## See Also

- [`docs/api/rig-loader.md`](../api/rig-loader.md) — `load_rig()` / `discover_rigs()` API
- [`docs/guide/radios.md`](radios.md) — supported radios and backend comparison
- [`docs/api/commands.md`](../api/commands.md) — using `CommandMap` with command functions

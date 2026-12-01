---
description: RigPlane's validation tools do not key the transmitter or start a tune cycle unless one flag, its full gate stack and an interactive YES are all present — the default, and what validate --tx-actuate does.
---

# TX Safety in Validation

**By default TX (PTT) and the antenna tuner are not actuated.** The
validation tools report the TX and tuner checks as `blocked` or
`manual_required` and key nothing. `--tx-allowed` and `--tuner-allowed`
alone only authorize those checks; they do not key anything either.

This page is about the validation tools, `rigplane validate` and
`rigplane radio-validate`. It does not describe the Web UI, the rigctld
server or the Python API, which transmit when you tell them to.

## `radio-validate` never keys

`rigplane radio-validate`, the profile-driven entry point, has no
`--tx-actuate` flag at all and never keys the transmitter. Even with
`--tx-allowed` / `--tuner-allowed`, those checks are operator-verified
(`manual_required`), and no override file can change that.

## The one exception: `validate --tx-actuate` does transmit

The older `rigplane validate` command has an opt-in `--tx-actuate` flag, and
it **does transmit**: with every gate below open, the `tx.ptt` check keys
PTT and the `tuner.tune` check starts an antenna-tuner tune cycle.

Where the radio exposes RF-power control, the PTT check sets RF power to the
minimum first — and refuses to transmit if that cannot be confirmed — then
keys for about a second, unkeys, and restores the original power. Plan for
more than that second: the transmit-state read-back that follows the key can
extend the key-down to about 6 s in total (about 1 s plus the per-check
timeout, 5 s by default). A radio with no power-control API cannot be
lowered, so it transmits at the power it is already set to.

!!! warning "Use a suitable antenna or dummy load"
    The radio transmits during both checks. Use them only on a suitable
    antenna or dummy load, on a frequency and at a power you are allowed to
    use.

### All of these must be present together

If any one is missing, nothing is keyed and the TX checks report
`blocked` / `manual_required` as usual:

- `--tx-actuate` itself;
- `--tx-allowed` (and `--tuner-allowed` for the tuner check);
- the hardware gates: `--hardware`, `--allow-hardware` and
  `RIGPLANE_VALIDATION_ALLOW_HARDWARE=1`;
- `--interactive`, with stdin attached to a real TTY. Without the flag, no
  prompter is built and the confirmation below is never asked; with the flag
  but a piped or CI stdin, it is ignored with a warning;
- an explicit YES to the interactive confirmation the tool then asks once
  before the TX checks run. This confirmation is asked on the terminal and
  is not answered by `--assume-yes`, so an unattended run cannot transmit.

VOX is not exercised by `--tx-actuate`; it stays `manual_required`. No
template or override file can turn actual transmission on: it is enabled
only by this command-line gate stack plus the interactive YES.

## Authorized is not the same as actuated

| State | How you get there | What the radio does |
|-------|-------------------|---------------------|
| Not authorized | no `--tx-allowed` / `--tuner-allowed` | The TX and tuner checks report `blocked`; nothing is keyed |
| Authorized | `--tx-allowed` / `--tuner-allowed` | The checks report `manual_required`: you verify them out of band; nothing is keyed |
| Actuated | `validate --tx-actuate` plus every gate above and an interactive YES | `tx.ptt` keys PTT; `tuner.tune` runs a tune cycle |

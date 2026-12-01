---
description: By default TX (PTT) and the antenna tuner are not actuated during validation; the opt-in exception is validate --tx-actuate.
---

# TX Safety in Validation

By default TX (PTT) and the antenna tuner are not actuated.

The opt-in exception is `rigplane validate --tx-actuate`, which **does transmit** only when hardware authorization (`--hardware`, `--allow-hardware`, `RIGPLANE_VALIDATION_ALLOW_HARDWARE=1`, and `--tx-allowed`) and an interactive TTY (`--interactive` on a real TTY with explicit confirmation) are both present.

!!! warning "Use a suitable antenna or dummy load"
    When `--tx-actuate` is used, use it only on a suitable antenna or dummy load,
    on a frequency and at a power you are allowed to use.

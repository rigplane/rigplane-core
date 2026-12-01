---
description: By default TX (PTT) and the antenna tuner are not actuated during validation; the opt-in exception is validate --tx-actuate.
---

# TX Safety in Validation

By default TX (PTT) and the antenna tuner are not actuated.

The opt-in exception is `rigplane validate --tx-actuate`, which **does transmit**.

!!! warning "Use a suitable antenna or dummy load"
    When `--tx-actuate` is used, use it only on a suitable antenna or dummy load,
    on a frequency and at a power you are allowed to use.

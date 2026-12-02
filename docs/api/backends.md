---
robots: noindex, follow
---

# Backends

Radio backend implementations (multi-radio architecture).

## Overview

The `backends` package contains radio-specific implementations of the abstract `Radio` protocol. Each backend handles connection, CI-V commands, and audio for a specific radio family.

## Backends

- `lan` (`LanBackendConfig`) — native network control for LAN-capable CI-V
  profiles, including the Icom IC-7610 and the Xiegu G7250 in wfview mode.
  The original IC-7300 profile is serial-only.
- `serial` (`SerialBackendConfig`) — native USB serial, routed to the
  model-specific implementation, including the shared `XieguSerialRadio`
  for the G7250 and X6200
- `yaesu-cat` (`YaesuCatBackendConfig`) — native Yaesu CAT serial
- `rigctld` (`RigctldBackendConfig`) — external `rigctld` process as a
  long-tail provider, consumed through the backend-neutral `Radio` protocol

Model-specific serial code lives in `icom7610/`, `ic7300/`, `ic705/` (also
home to `XieguSerialRadio`) and `ic9700/`. The external-provider client lives
in `rigctld_client/`. Run `rigplane models` to see the backends offered for
each shipped profile.

## See Also

- [Radio Protocol](../radio-protocol.md)
- [Public API Surface](public-api-surface.md)

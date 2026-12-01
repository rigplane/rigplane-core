---
robots: noindex, follow
---

# Backends

Radio backend implementations (multi-radio architecture).

## Overview

The `backends` package contains radio-specific implementations of the abstract `Radio` protocol. Each backend handles connection, CI-V commands, and audio for a specific radio family.

## Backends

- `lan` (`LanBackendConfig`) — native Icom LAN for any profiled Icom model
- `serial` (`SerialBackendConfig`) — native USB serial, routed to the
  model-specific backend (`icom7610`, `ic7300`, `ic705`, `ic9700`)
- `yaesu-cat` (`YaesuCatBackendConfig`) — native Yaesu CAT serial
- `rigctld` (`RigctldBackendConfig`) — external `rigctld` process as a
  long-tail provider, consumed through the backend-neutral `Radio` protocol

Model-specific serial code lives in `icom7610/`, `ic7300/`, `ic705/` and
`ic9700/`; the external-provider client in `rigctld_client/`.

## See Also

- [Radio Protocol](../radio-protocol.md)
- [Public API Surface](public-api-surface.md)

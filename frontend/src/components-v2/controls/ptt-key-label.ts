import type { ManagedTxClaim } from '../../semantic/rx-tx-surface';

/**
 * MOR-6429 — the ONE text rule for the two mobile PTT keys: PttFab
 * (portrait) and the landscape strip key read this, so both orientations
 * name the same state the same way. `mode` is the key's own state
 * (idle/held/latched); `claim` is the shared `txClaim` readback both keys
 * already render. A latch with no confirming readback keeps the
 * keying wording, never a bare TX — the initial confirmation wait.
 */
export type PttKeyMode = 'idle' | 'held' | 'latched';

export type PttKeyLabel = 'PTT' | 'TX' | 'TX…' | 'TX LOCK' | 'TX… LOCK' | 'KEYING…';

export function pttKeyLabel(mode: PttKeyMode, claim: ManagedTxClaim): PttKeyLabel {
  if (mode === 'latched') {
    if (claim === 'on-air') return 'TX LOCK';
    if (claim === 'unconfirmed') return 'TX… LOCK';
    return 'KEYING…';
  }
  if (mode === 'held') {
    if (claim === 'on-air') return 'TX';
    if (claim === 'unconfirmed') return 'TX…';
  }
  return 'PTT';
}

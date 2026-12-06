import type { ManagedTransmitDocument } from '$lib/types/managed-transmit';

export type ManagedTxPhase = 'idle' | 'key-confirm-pending' | 'active' | 'releasing' | 'failed';
export type ManagedTxIntent = 'momentary' | 'latched' | null;

/** Read-only browser projection of the server ManagedTxAuthority document. */
export interface ManagedTxState {
  phase: ManagedTxPhase;
  intent: ManagedTxIntent;
  radioTx: 'off' | 'on' | 'unknown';
  txRisk: 'none' | 'uncertain' | 'confirmed-on';
  fault: string | null;
  faultDetail: null;
  fresh: boolean;
  /**
   * MOR-4934 — controller memory, not server state. True once a fresh
   * snapshot has been published since the last provider-generation boundary
   * (a different radio). The pure projection below carries no history and
   * always reports false; the owning `ManagedTxController` latches the real
   * value. Connection loss and reconnects preserve it.
   */
  everFresh: boolean;
  /**
   * MOR-4934 — controller memory, not server state. True after a press
   * refused for unavailable authority, until a fresh snapshot supersedes it
   * (the refusal toast already recorded it) or a new authority context
   * resets it. Keeps a refused press visible instead of silently vanishing.
   */
  refusedStalePress: boolean;
  releaseRequired: boolean;
  configuredSeconds: number | null;
  remainingMs: number | null;
  lastOperation: 'ptt_on' | 'transmit_on' | 'force_receive' | null;
}

const UNKNOWN: ManagedTxState = Object.freeze({
  phase: 'idle', intent: null, radioTx: 'unknown', txRisk: 'none',
  fault: null, faultDetail: null,
  fresh: false, everFresh: false, refusedStalePress: false,
  releaseRequired: false, configuredSeconds: null,
  remainingMs: null, lastOperation: null,
});

// `satisfies` fails type-checking when this map misses or adds a `ManagedTxState` field.
const MANAGED_TX_FIELDS = Object.keys({
  phase: true, intent: true, radioTx: true, txRisk: true, fault: true, faultDetail: true,
  fresh: true, everFresh: true, refusedStalePress: true,
  releaseRequired: true, configuredSeconds: true, remainingMs: true,
  lastOperation: true,
} satisfies Record<keyof ManagedTxState, true>) as ReadonlyArray<keyof ManagedTxState>;

export function sameManagedTxState(a: ManagedTxState, b: ManagedTxState): boolean {
  return MANAGED_TX_FIELDS.every((field) => a[field] === b[field]);
}

export function projectManagedTx(
  document: ManagedTransmitDocument | null,
  stale: boolean,
  remainingMs: number | null = null,
): ManagedTxState {
  if (document === null || stale || document.managedTransmit.status !== 'available') return UNKNOWN;
  const managed = document.managedTransmit;
  const radioTx = document.txObservation.observedPtt;
  const intent: ManagedTxIntent = managed.intent.kind === 'transmit'
    ? 'latched'
    : managed.intent.kind === 'ptt' ? 'momentary' : null;
  const txRisk = radioTx === 'on'
    ? 'confirmed-on'
    : managed.releaseRequired || managed.intent.kind !== 'rx' ? 'uncertain' : 'none';
  let phase: ManagedTxPhase;
  if (managed.lastError !== null) phase = 'failed';
  else if (managed.intent.kind === 'rx' && managed.releaseRequired) phase = 'releasing';
  else if (managed.intent.kind === 'rx') phase = 'idle';
  else phase = radioTx === 'on' ? 'active' : 'key-confirm-pending';
  return Object.freeze({
    phase, intent, radioTx, txRisk,
    fault: managed.lastError, faultDetail: null, fresh: true,
    // No history here by construction: a pure function of one document
    // cannot know whether an earlier snapshot was fresh. The controller
    // overlays its latch; hand-built snapshots read as never-fresh.
    everFresh: false, refusedStalePress: false,
    releaseRequired: managed.releaseRequired,
    configuredSeconds: managed.tot.configuredSeconds,
    remainingMs,
    lastOperation: managed.lastActuation?.operation ?? null,
  });
}

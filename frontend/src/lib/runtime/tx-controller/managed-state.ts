import type { ManagedTransmitDocument, TxReadbackSupport } from '$lib/types/managed-transmit';

export type ManagedTxPhase = 'idle' | 'key-confirm-pending' | 'active' | 'releasing' | 'failed';
export type ManagedTxIntent = 'momentary' | 'latched' | null;

/** Read-only browser projection of the server ManagedTxAuthority document. */
export interface ManagedTxState {
  phase: ManagedTxPhase;
  intent: ManagedTxIntent;
  radioTx: 'off' | 'on' | 'unknown';
  txRisk: 'none' | 'uncertain' | 'confirmed-on';
  /** MOR-5433 round 2: the profile-declared TX-readback capability. Absent
   *  (older server, hand-built fixture) reads as `supported`, the previous
   *  behaviour. */
  txReadback?: TxReadbackSupport;
  fault: string | null;
  /** MOR-5433: notice about what the radio answered; never a fault. */
  notice?: string | null;
  faultDetail: null;
  fresh: boolean;
  releaseRequired: boolean;
  configuredSeconds: number | null;
  remainingMs: number | null;
  lastOperation: 'ptt_on' | 'transmit_on' | 'force_receive' | null;
}

const UNKNOWN: ManagedTxState = Object.freeze({
  phase: 'idle', intent: null, radioTx: 'unknown', txRisk: 'none',
  txReadback: 'supported',
  fault: null, notice: null, faultDetail: null,
  fresh: false, releaseRequired: false, configuredSeconds: null,
  remainingMs: null, lastOperation: null,
});

// `satisfies` fails type-checking when this map misses or adds a `ManagedTxState` field.
const MANAGED_TX_FIELDS = Object.keys({
  phase: true, intent: true, radioTx: true, txRisk: true, txReadback: true, fault: true, notice: true, faultDetail: true,
  fresh: true, releaseRequired: true, configuredSeconds: true, remainingMs: true,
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
  // A notice is not a failed state: older servers carried the MOR-5433
  // notices in `lastError`, so those codes read as `notice` here too —
  // the one place that classification happens.
  const noticeCodes = ['radio_not_transmitting', 'tx_state_unknown'];
  const notice = managed.notice ?? (managed.lastError !== null && noticeCodes.includes(managed.lastError) ? managed.lastError : null);
  const fault = notice !== null && managed.lastError === notice ? null : managed.lastError;
  let phase: ManagedTxPhase;
  if (fault !== null) phase = 'failed';
  else if (managed.intent.kind === 'rx' && managed.releaseRequired) phase = 'releasing';
  else if (managed.intent.kind === 'rx') phase = 'idle';
  else phase = radioTx === 'on' ? 'active' : 'key-confirm-pending';
  return Object.freeze({
    phase, intent, radioTx, txRisk,
    txReadback: document.txObservation.txReadback ?? 'supported',
    fault, notice, faultDetail: null, fresh: true,
    releaseRequired: managed.releaseRequired,
    configuredSeconds: managed.tot.configuredSeconds,
    remainingMs,
    lastOperation: managed.lastActuation?.operation ?? null,
  });
}

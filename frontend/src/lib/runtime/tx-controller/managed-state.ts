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
  txReadback: 'supported',
  fault: null, notice: null, faultDetail: null,
  fresh: false, everFresh: false, refusedStalePress: false,
  releaseRequired: false, configuredSeconds: null,
  remainingMs: null, lastOperation: null,
});

// `satisfies` fails type-checking when this map misses or adds a `ManagedTxState` field.
const MANAGED_TX_FIELDS = Object.keys({
  phase: true, intent: true, radioTx: true, txRisk: true, txReadback: true, fault: true, notice: true, faultDetail: true,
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
  retainedClaim = false,
): ManagedTxState {
  if (document === null || document.managedTransmit.status !== 'available') return UNKNOWN;
  const managed = document.managedTransmit;
  const observedPtt = document.txObservation.observedPtt;
  // MOR-5457: a stale document is the LAST server truth, not no truth.
  // The control socket is gone (the server closes it while it reconnects
  // the radio after an uncertain release), so the observation is no
  // longer verified: `radioTx` reads `unknown` and a held or owed TX
  // reads as uncertain risk. The claim (`txClaim`, the one shared rule)
  // therefore keeps the hollow lamp and the UNKEY control through the
  // reconnect instead of going dark while the radio may still be
  // transmitting. Plain verified RX keeps risk `none`, so no lamp
  // appears. The retained claim is claim-only: it carries no intent and
  // no held phase, so it can never route a gesture or hide a PTT control
  // (a new press after recovery behaves exactly as on a plain stale
  // snapshot), and it is never rendered as confirmed TX.
  // A fresh document from a new generation that has not yet observed RX
  // (`observedPtt: 'unknown'`, no debt of its own) likewise keeps the
  // retained claim as uncertain risk — with its own idle phase and no
  // intent — until positive RX evidence (`observedPtt: 'off'` with no
  // release owed) arrives; the caller owns that retention flag. A radio
  // without TX readback (`txReadback: 'unsupported'`) never observes RX:
  // there an unobserved RX is not a pending observation, and a fresh
  // document is read by its own facts alone, never by the retained claim.
  const txReadback = managed.txReadback ?? 'supported';
  const owed = managed.releaseRequired || managed.intent.kind !== 'rx' || observedPtt === 'on';
  const radioTx = stale ? 'unknown' : observedPtt;
  const intent: ManagedTxIntent = stale ? null
    : managed.intent.kind === 'transmit'
      ? 'latched'
      : managed.intent.kind === 'ptt' ? 'momentary' : null;
  const txRisk = stale
    ? owed ? 'uncertain' : 'none'
    : radioTx === 'on'
      ? 'confirmed-on'
      : managed.releaseRequired || managed.intent.kind !== 'rx' ? 'uncertain'
        : retainedClaim && observedPtt !== 'off' && txReadback !== 'unsupported' ? 'uncertain' : 'none';
  // A notice is not a failed state: older servers carried the MOR-5433
  // notices in `lastError`, so those codes read as `notice` here too —
  // the one place that classification happens.
  const noticeCodes = ['radio_not_transmitting', 'tx_state_unknown'];
  const notice = managed.notice ?? (managed.lastError !== null && noticeCodes.includes(managed.lastError) ? managed.lastError : null);
  const fault = notice !== null && managed.lastError === notice ? null : managed.lastError;
  let phase: ManagedTxPhase;
  if (stale) phase = fault !== null ? 'failed' : owed ? 'releasing' : 'idle';
  else if (fault !== null) phase = 'failed';
  else if (managed.intent.kind === 'rx' && managed.releaseRequired) phase = 'releasing';
  else if (managed.intent.kind === 'rx') phase = 'idle';
  else phase = radioTx === 'on' ? 'active' : 'key-confirm-pending';
  return Object.freeze({
    phase, intent, radioTx, txRisk,
    txReadback,
    fault, notice, faultDetail: null, fresh: !stale,
    // No history here by construction: a pure function of one document
    // cannot know whether an earlier snapshot was fresh. The controller
    // overlays its latch; hand-built snapshots read as never-fresh.
    everFresh: false, refusedStalePress: false,
    releaseRequired: managed.releaseRequired,
    configuredSeconds: managed.tot.configuredSeconds,
    remainingMs: stale ? null : remainingMs,
    lastOperation: managed.lastActuation?.operation ?? null,
  });
}

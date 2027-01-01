/**
 * MOR-2718 — the RX/TX surface's code lists, as runtime constants.
 *
 * Pure: no DOM, no Svelte, no i18n import chain, so the Node-side
 * Playwright page scan (`tests/e2e/placeholder-guard/page-scan.spec.ts`)
 * and the internal-identifier rule can load it. `rx-tx-surface.ts`
 * derives its `KeyBlockedReason` and `TxIneligibilityReason` unions from
 * these lists, so each code is written exactly once.
 */
export const KEY_BLOCKED_REASON_CODES = [
  'tx-target-unknown', 'tx-permit-denied', 'tx-permit-unknown',
  'tx-fault', 'tx-busy', 'radio-transmitting', 'rf-state-unknown',
] as const;
export type KeyBlockedReasonCode = (typeof KEY_BLOCKED_REASON_CODES)[number];

/**
 * MOR-1792: the `not-eligible` refusal's per-leg codes. Re-exported by
 * `rx-tx-surface.ts`, which keeps the ADR-invariant seam (no TX reducer
 * import).
 */
export const FAULT_REASON_CODES = [
  'cat-ptt-unavailable', 'browser-tx-audio-unavailable', 'control-not-live',
  'tx-permit-not-allowed', 'tx-target-unknown', 'ptt-not-off',
  'ptt-not-authoritative', 'no-confirmed-ptt-off', 'authority-epoch-mismatch',
] as const;

/**
 * MOR-4978 — the informational completed-cut fault code.
 *
 * A TOT cut that drained cleanly lands in `lastError` as `tot_expired`,
 * but it is NOT a blocking fault: the over is over, the release is
 * settled, and a new key is admitted at once. Every surface that
 * classifies fault codes (the badge, the recovery note, the key-blocked
 * hint, the narrow layout) reads this ONE predicate — never a second
 * `=== 'tot_expired'` table elsewhere.
 */
export const COMPLETED_CUT_FAULT = 'tot_expired';
/** True for a fault that reports a completed cut rather than a blocking fault. */
export const isCompletedCutFault = (fault: string | null | undefined): boolean =>
  fault === COMPLETED_CUT_FAULT;

/**
 * MOR-5433 — the accepted-but-silent notice code.
 *
 * The key command was accepted yet the readback kept reporting receive.
 * It is informational like a completed cut (never key-blocking), but it is
 * not a completed cut: the over produced no RF at all, so it keeps its own
 * sentence and its own predicate. Surfaces that classify faults
 * (the key-blocked hint, the recovery note) read this predicate — never a
 * second `=== 'radio_not_transmitting'` table elsewhere.
 */
export const NOT_TRANSMITTING_FAULT = 'radio_not_transmitting';
/** True for the accepted-but-silent notice rather than a blocking fault. */
export const isNotTransmittingNotice = (fault: string | null | undefined): boolean =>
  fault === NOT_TRANSMITTING_FAULT;

/**
 * MOR-5433 round 2 — the accepted-key-with-unknown-TX-state notice code.
 *
 * The key command was accepted yet at the same one-shot deadline the
 * readback was neither clearly receive nor clearly transmit (unknown,
 * stale, or the radio stopped answering). Same informational class as the
 * accepted-but-silent notice: never key-blocking, never a refusal — the
 * fault line and the support report carry it. Surfaces that classify
 * faults read this predicate — never a second `=== 'tx_state_unknown'`
 * table elsewhere.
 */
export const UNKNOWN_TX_STATE_FAULT = 'tx_state_unknown';
/** True for the unknown-TX-state notice rather than a blocking fault. */
export const isUnknownTxStateNotice = (fault: string | null | undefined): boolean =>
  fault === UNKNOWN_TX_STATE_FAULT;

/**
 * MOR-6189 — the release-unconfirmed notice code.
 *
 * The authority gave up waiting for the radio to confirm the end of the
 * transmission: the release is no longer owed (`releaseRequired: false`),
 * the key is admitted at once, and the confirmation debt is reported as
 * this notice — never a fault, never key-blocking (a missing confirmation
 * of a release must never block a key). Surfaces that classify notices
 * read this predicate — never a second `=== 'release_unconfirmed'` table
 * elsewhere.
 */
export const RELEASE_UNCONFIRMED_NOTICE = 'release_unconfirmed';
/** True for the release-unconfirmed notice rather than a blocking fault. */
export const isReleaseUnconfirmedNotice = (fault: string | null | undefined): boolean =>
  fault === RELEASE_UNCONFIRMED_NOTICE;

/**
 * MOR-4822 — the computer-sound DATA switch notice code.
 *
 * The key command was accepted yet DATA could not be turned on for the
 * computer's sound, so the voice may not go out. Same informational class
 * as the other notices: never key-blocking, never a refusal — the fault
 * line and the support report carry it. Surfaces that classify notices
 * read this predicate — never a second `=== 'computer_sound_needs_data_on'`
 * table elsewhere.
 */
export const COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE = 'computer_sound_needs_data_on';
/** True for the computer-sound DATA notice rather than a blocking fault. */
export const isComputerSoundNeedsDataOnNotice = (fault: string | null | undefined): boolean =>
  fault === COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE;
export type FaultReasonCode = (typeof FAULT_REASON_CODES)[number];

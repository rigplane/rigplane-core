/**
 * MOR-1064 — the semantic RX/TX status and action vocabulary.
 *
 * Pure. It maps (a) the MOR-1062 `RadioViewModel` and (b) a snapshot of the
 * server-owned TX projection onto the words the operator reads. It never
 * computes TX truth, never keys anything, and never imports the TX controller.
 * It renders the server projection rather than becoming a second authority.
 *
 * Every mapping fails CLOSED: an unrecognised phase reads as "keying in
 * progress", an unobserved RF state reads as "unknown" rather than RX, and any
 * doubt renders as unknown. ForceOFF remains ungated.
 */
import { t } from '$lib/i18n';
import { BLOCKED_REASON_KEY } from '$lib/i18n/blocked-reasons';
import type { DisabledReason, DisabledReasonCode, RadioViewModel, TxTargetViewModel } from './radio-view-model';
import { COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE, FAULT_REASON_CODES, KEY_BLOCKED_REASON_CODES, NOT_TRANSMITTING_FAULT, RELEASE_UNCONFIRMED_NOTICE, UNKNOWN_TX_STATE_FAULT, isCompletedCutFault } from './rx-tx-codes';

/**
 * The subset of the managed server projection this surface reads. `fault` stays `string | null`
 * deliberately: a fault code this surface has never heard of must still show.
 * `faultDetail` (MOR-1792) is `string[]` for the same reason and is OPTIONAL,
 * so a caller that predates it — or a fault that carries no detail — renders
 * exactly as before.
 */
export interface TxAuthoritySnapshot {
  phase: 'idle' | 'audio-start-pending' | 'key-confirm-pending' | 'active' | 'releasing' | 'failed';
  intent: 'momentary' | 'latched' | null;
  radioTx: 'off' | 'on' | 'unknown';
  txRisk: 'none' | 'uncertain' | 'confirmed-on';
  /** MOR-5433 round 4: a release is still owed to the radio. Absent
   *  (older server, hand-built fixture) reads as not owed; `txRisk`
   *  still carries the same debt in those snapshots. */
  releaseRequired?: boolean;
  /** MOR-5777: what the last command to the radio was. Absent reads as unknown. */
  lastOperation?: 'ptt_on' | 'transmit_on' | 'force_receive' | null;
  /** MOR-5433 round 2: the profile-declared TX-readback capability. Absent
   *  (older server, hand-built fixture) reads as `supported`. */
  txReadback?: 'supported' | 'unsupported';
  fault: string | null;
  /** MOR-5433: notice about what the radio answered; never a fault. */
  notice?: string | null;
  faultDetail?: readonly string[] | null;
  fresh?: boolean;
}

export type RfState = 'receiving' | 'transmitting' | 'uncertain' | 'unknown';
export type TxSessionState = 'idle' | 'pending' | 'keyed' | 'releasing' | 'failed';
/** MOR-2718: derived from `KEY_BLOCKED_REASON_CODES` (`rx-tx-codes.ts`), so the
 *  page guard's identifier vocabulary and this surface read one list. */
export type KeyBlockedReason = (typeof KEY_BLOCKED_REASON_CODES)[number];

/** Passive RX/unknown stay quiet; confirmed and uncertain TX remain explicit without relying on colour.
 *  MOR-2671: uncertain reads `TX` too — the distinction from confirmed TX is the hollow MARK below
 *  (and, at the component level, the unconfirmed accessible sentence), never a `?` in the text. */
export const RF_LABEL: Record<RfState, string> = { receiving: '', transmitting: 'TX', uncertain: 'TX', unknown: '' };
export const RF_MARK: Record<RfState, string> = { receiving: '', transmitting: '▲', uncertain: '△', unknown: '' };
/**
 * MOR-2671: bare `TX` alone would read as CONFIRMED when the state is uncertain. The accessible
 * name says so in words — no `?` and no `unknown` — through this one catalog sentence. `null`
 * for every other state: those names stay their own text.
 */
export const RF_UNCONFIRMED_KEY = 'core.rxTx.rf.unconfirmed';
export const rfUnconfirmedLabel = (state: RfState): string | null =>
  state === 'uncertain' ? t(RF_UNCONFIRMED_KEY) : null;
export const SESSION_LABEL: Record<TxSessionState, string> = { idle: 'ready', pending: 'keying', keyed: 'key down', releasing: 'releasing', failed: 'fault' };
/**
 * MOR-1474: pre-i18n literal English, kept ONLY for `AntennaSurface.svelte`'s
 * `ANTENNA_BLOCKED_LABEL = { ...BLOCKED_LABEL, ... }` type-exhaustiveness
 * spread over `Record<AntennaSwitchBlock, string>`. `antennaSwitchBlocks`
 * (AntennaSurface.svelte) only ever returns `'tx-busy'`,
 * `'radio-transmitting'` or `'rf-state-unknown'` — all THREE of which
 * `ANTENNA_BLOCKED_LABEL` immediately overrides with its own antenna-specific
 * wording — so the other four entries here are structurally unreachable in
 * that surface and are NOT locale-routed. The operator-reachable render
 * paths (`RxTxSurface.svelte`, `TxAuxSurface.svelte`) use `blockedLabel()`
 * below instead, never this object. AntennaSurface's own strings are out of
 * MOR-1474 scope (not named by the ticket; changing them would require
 * touching a fifth surface for zero operator-visible benefit, since none of
 * these four values ever reach its DOM).
 */
export const BLOCKED_LABEL: Record<KeyBlockedReason, string> = {
  'tx-target-unknown': 'TX target not observed',
  'tx-permit-denied': 'frequency outside the configured TX ranges',
  'tx-permit-unknown': 'TX permit unknown',
  'tx-fault': 'unresolved TX fault',
  'tx-busy': 'a TX lease is already in progress',
  'radio-transmitting': 'the radio is already transmitting',
  'rf-state-unknown': 'RF state unknown',
};

/**
 * MOR-1474: the catalog keys behind each `KeyBlockedReason` — operator-
 * legible, i18n-routed text for the REAL render paths (`RxTxSurface`,
 * `TxAuxSurface`). The table itself lives in
 * `$lib/i18n/blocked-reasons.ts`: adapters may import only semantic
 * CONTRACT types (v3 ADR), so the value resolver `blockedReasonLabel`
 * and the table sit on the lib side of the seam; this surface keeps
 * only its typed `blockedLabel` wrapper.
 */
const BLOCKED_KEY: Record<KeyBlockedReason, string> = BLOCKED_REASON_KEY;
/** Resolves a `KeyBlockedReason` to its operator-legible sentence in the
 *  active locale — called fresh on every render so it stays correct across
 *  a live locale switch (MOR-1448 `reasonLabel` precedent). */
export const blockedLabel = (code: KeyBlockedReason): string => t(BLOCKED_KEY[code]);

/**
 * MOR-1890: the wire→semantic naming seam for TX-interlock refusals. The
 * server delivers a `failed` lifecycle with `{blockedBy: 'tx_interlock',
 * reason: <snake_case code>}`; this surface keys its blocked vocabulary off
 * kebab-case, so the mapping step below is where the two spellings meet.
 * An unrecognised wire code must NOT produce a `KeyBlockedReason` — the
 * refusal then falls back to the raw server message rather than being
 * swallowed by a wrong label.
 */
const REFUSAL_BY_WIRE_CODE: Readonly<Record<string, KeyBlockedReason>> = Object.freeze({
  rf_state_unknown: 'rf-state-unknown',
  radio_transmitting: 'radio-transmitting',
});
/** A wire refusal code, if and only if it is one this surface has heard of. */
export const refusalBlockedReason = (code: string): KeyBlockedReason | undefined =>
  Object.prototype.hasOwnProperty.call(REFUSAL_BY_WIRE_CODE, code)
    ? REFUSAL_BY_WIRE_CODE[code] : undefined;
/**
 * MOR-1890: the refusal-code → operator-sentence resolver. Moved to
 * `$lib/i18n/blocked-reasons` so `lib/runtime/adapters` (importing only
 * semantic CONTRACT types per the v3 ADR) can reach it — re-exported here
 * to keep this module's surface unchanged.
 */
export { blockedReasonLabel } from '$lib/i18n/blocked-reasons';

export type TxTargetUnknownReason = Extract<TxTargetViewModel, { status: 'unknown' }>['reason'];
/** MOR-1474: `view.txTarget`'s four `status: 'unknown'` reasons
 *  (`radio-view-model.ts`), each backed by ITS OWN catalog key rather than
 *  interpolating the raw enum word into prose (no `{status}`/`{reason}`
 *  placeholder ever receives one of these codes directly) — the same F4
 *  doctrine MOR-1448 established for `txPermit.status`. Per the Python
 *  source (`core/tx_target.py`, `web/radio_poller.py`, `yaesu_cat/
 *  observations.py`): `not-observed`/`stale` are transient poll states with
 *  no operator action that resolves them any faster, `unsupported` is a
 *  PERMANENT fact about this radio model (no CAT emitter for tx_target at
 *  all, or a CI-V VFO scheme the MOR-1496 derivation does not cover), and
 *  `contradiction` is an anomaly in already-observed inputs — none of the
 *  four gets a fabricated remedy (MOR-1448 review F1). */
const TARGET_REASON_KEY: Record<TxTargetUnknownReason, string> = {
  'not-observed': 'core.rxTx.target.reason.notObserved',
  stale: 'core.rxTx.target.reason.stale',
  unsupported: 'core.rxTx.target.reason.unsupported',
  contradiction: 'core.rxTx.target.reason.contradiction',
};
export const targetUnknownReason = (reason: TxTargetUnknownReason): string =>
  t(TARGET_REASON_KEY[reason]);
/** The rendered "TX target unknown" line, assembled through ONE catalog key
 *  so the per-reason sentence above is never interpolated as a bare
 *  fragment without the surrounding verdict. */
export const targetUnknownMessage = (reason: TxTargetUnknownReason): string =>
  t('core.rxTx.target.unknown', { reason: targetUnknownReason(reason) });

/**
 * MOR-1792: the `not-eligible` refusal's per-leg codes — moved to
 * `rx-tx-codes.ts` (MOR-2718) so the page guard's scan can import them;
 * re-exported here to keep this module's surface unchanged.
 */
export { COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE, FAULT_REASON_CODES, NOT_TRANSMITTING_FAULT, UNKNOWN_TX_STATE_FAULT, isCompletedCutFault, isComputerSoundNeedsDataOnNotice, isNotTransmittingNotice, isReleaseUnconfirmedNotice, isUnknownTxStateNotice } from './rx-tx-codes';
export type TxIneligibilityReason = (typeof FAULT_REASON_CODES)[number];
/**
 * Per-leg catalog keys. Same F4 doctrine as `TARGET_REASON_KEY` above: each
 * code gets its OWN sentence rather than having the raw enum word
 * interpolated into prose, and none of them fabricates a remedy the operator
 * cannot perform. `ptt-not-authoritative` and `no-confirmed-ptt-off` are the
 * two the MOR-1792 bench session needed and never got.
 */
const FAULT_REASON_KEY: Record<TxIneligibilityReason, string> = {
  'cat-ptt-unavailable': 'core.rxTx.fault.reason.catPttUnavailable',
  'browser-tx-audio-unavailable': 'core.rxTx.fault.reason.browserTxAudioUnavailable',
  'control-not-live': 'core.rxTx.fault.reason.controlNotLive',
  'tx-permit-not-allowed': 'core.rxTx.fault.reason.permitNotAllowed',
  'tx-target-unknown': 'core.rxTx.fault.reason.targetUnknown',
  'ptt-not-off': 'core.rxTx.fault.reason.pttNotOff',
  'ptt-not-authoritative': 'core.rxTx.fault.reason.pttNotAuthoritative',
  'no-confirmed-ptt-off': 'core.rxTx.fault.reason.noConfirmedPttOff',
  'authority-epoch-mismatch': 'core.rxTx.fault.reason.authorityEpochMismatch',
};
const isFaultReason = (code: string): code is TxIneligibilityReason =>
  Object.prototype.hasOwnProperty.call(FAULT_REASON_KEY, code);
/** One failing eligibility leg, as the operator's own sentence. */
export const faultReasonLabel = (code: TxIneligibilityReason): string => t(FAULT_REASON_KEY[code]);
/** The legs this surface can put into words, in the order the authority reported them. */
export const faultReasons = (tx: TxAuthoritySnapshot): readonly TxIneligibilityReason[] =>
  (tx.faultDetail ?? []).filter(isFaultReason);
/**
 * The operator-legible fault line (MOR-1792, per the MOR-1783 owner decision
 * that fault text names the CAUSE). A fault the authority annotated with legs
 * reads as the causes; a named cut with its own sentence (`radio_refused`,
 * the MOR-4978 TOT cut `tot_expired`) reads as that sentence, never the raw
 * code. Anything else keeps showing its raw code, because a code this surface
 * has never heard of must still reach the operator rather than being
 * swallowed by a friendly generic sentence.
 */
export function faultMessage(tx: TxAuthoritySnapshot): string {
  if (tx.fault === 'radio_refused') {
    return t('core.toast.txRadioRefused');
  }
  // MOR-5777: the radio refused the stop, or has not confirmed it, and the
  // release is still owed, so the server keeps sending it. Both codes in any
  // other case stay raw codes.
  if (tx.lastOperation === 'force_receive' && tx.releaseRequired) {
    if (tx.fault === 'rejected') return t('core.rxTx.fault.releaseRefused');
    if (tx.fault === 'uncertain') return t('core.rxTx.fault.releaseUncertain');
  }
  if (tx.fault === NOT_TRANSMITTING_FAULT) {
    return t('core.toast.txRadioNotTransmitting');
  }
  if (tx.fault === UNKNOWN_TX_STATE_FAULT) {
    return t('core.toast.txStateUnknown');
  }
  if (tx.notice === NOT_TRANSMITTING_FAULT) {
    return t('core.toast.txRadioNotTransmitting');
  }
  if (tx.notice === UNKNOWN_TX_STATE_FAULT) {
    return t('core.toast.txStateUnknown');
  }
  // MOR-6189: the give-up notice — the authority stopped waiting for the
  // release confirmation — gets its own sentence, never the raw code.
  if (tx.notice === RELEASE_UNCONFIRMED_NOTICE) {
    return t('core.toast.txReleaseUnconfirmed');
  }
  // MOR-4822: the computer-sound DATA switch failed — the key went out
  // without its sound path. Same notice-only line as the other notices:
  // it never reads as a transmit failure and never disables anything.
  if (tx.notice === COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE) {
    return t('core.toast.txComputerSoundNeedsDataOn');
  }
  if (isCompletedCutFault(tx.fault)) {
    return t('core.toast.txTotExpired');
  }
  const reasons = faultReasons(tx);
  return reasons.length > 0
    ? t('core.rxTx.fault.causes', { reasons: reasons.map(faultReasonLabel).join('; ') })
    : t('core.rxTx.fault.code', { code: tx.fault ?? '' });
}

const SESSION_BY_PHASE: Record<TxAuthoritySnapshot['phase'], TxSessionState> = {
  idle: 'idle', 'audio-start-pending': 'pending', 'key-confirm-pending': 'pending', active: 'keyed', releasing: 'releasing', failed: 'failed',
};

/** 'receiving' requires a positively observed OFF and zero TX risk; anything else is doubt. */
export function rfState(tx: TxAuthoritySnapshot): RfState {
  if (tx.radioTx === 'on' || tx.txRisk === 'confirmed-on') return 'transmitting';
  if (tx.txRisk === 'uncertain') return 'uncertain';
  return tx.radioTx === 'off' && tx.txRisk === 'none' ? 'receiving' : 'unknown';
}

/** An unrecognised phase reads as 'pending' — never as 'idle' ("nothing is happening"). */
export const txSessionState = (tx: TxAuthoritySnapshot): TxSessionState =>
  SESSION_BY_PHASE[tx.phase] ?? 'pending';

/**
 * MOR-5433 round 2 — the ONE rule every TX chrome reads: the indicator
 * follows the radio's readback, not our command.
 *
 * - `on-air`: the readback says transmitting — the only state that may
 *   render a bare `TX`.
 * - `keying`: our key is outstanding but the readback has not said on yet
 *   and the last observation still positively says receive — render the
 *   keying wording, never `TX`. This is the initial confirmation wait.
 * - `unconfirmed`: our key is outstanding and TX is not currently
 *   confirmed — the radio declares no TX readback at all, or a readback
 *   that had been observed is lost/expired (`radioTx: 'unknown'` with
 *   uncertain risk) while the key is still held — render the unconfirmed
 *   mark, never a bare `TX`. A transmission that was on the air does not
 *   go dark just because its observation expired.
 * - `owed`: the release is still owed without a confirming RX readback —
 *   the releasing phase, a failed release that still owes the release
 *   (`releaseRequired`), or the same debt seen only as uncertain TX risk.
 *   The legacy fail-closed hollow TX, unchanged: the possible-TX warning
 *   stays lit on every surface until RX is verified, and the portrait
 *   control offers UNKEY instead of PTT (MOR-5456). This ONE claim drives
 *   both; no surface re-derives the debt.
 * - `owed-on-air`: the same owed release, but the readback still says TX.
 *   The portrait control still offers UNKEY (never an idle PTT while the
 *   transmitter is reported keyed), while the possible-TX lamp keeps the
 *   solid confirmed-TX look; the hollow `owed` look returns only once the
 *   readback stops saying TX, and PTT returns once RX is verified.
 * - `none`: no intent outstanding — chrome follows `rfState()` as before.
 *
 * MOR-5457: a stale projection (the control socket is down while the
 * server reconnects the radio) retains the last claim through this same
 * rule — the projection keeps the debt and intent, unverified — so the
 * lamp and UNKEY stay up through the reconnect and clear only when a
 * fresh state verifies RX.
 *
 * One shared mechanism for every radio and every surface; no per-model
 * branches anywhere.
 */
export type ManagedTxClaim = 'on-air' | 'keying' | 'unconfirmed' | 'owed' | 'owed-on-air' | 'none';

/** Whether managed intent is still held (the key window, fault included). */
const intentHeld = (tx: TxAuthoritySnapshot): boolean =>
  tx.phase === 'key-confirm-pending'
  || tx.phase === 'active'
  || (tx.phase === 'failed' && tx.intent !== null);

/** Whether the radio declares a TX-state readback (absent reads as yes). */
const readbackSupported = (tx: TxAuthoritySnapshot): boolean =>
  tx.txReadback !== 'unsupported';

/** Whether a release is still owed (round 4 spellings of the one debt). */
const releaseOwed = (tx: TxAuthoritySnapshot): boolean =>
  tx.phase === 'releasing' || tx.releaseRequired === true || tx.txRisk === 'uncertain';

/** Whether the readback says the radio is transmitting. */
const readbackOn = (tx: TxAuthoritySnapshot): boolean =>
  tx.radioTx === 'on' || tx.txRisk === 'confirmed-on';

export function txClaim(tx: TxAuthoritySnapshot): ManagedTxClaim {
  // An owed release outranks the readback for the CONTROL: whatever the
  // readback says, the portrait offers UNKEY, never an idle PTT while a
  // release is still owed. A held key (intent not RX) is not owed, so a
  // normal transmit keeps its normal TX/PTT controls. Round 4: a failed
  // release projects as phase 'failed' with no intent, which used to fall
  // through to 'none' and darken the possible-TX lamp that the pre-feature
  // code kept lit for uncertain risk. The debt is owed until RX is
  // verified, in every projection spelling of it; while the readback
  // still says TX the claim keeps the solid confirmed-TX lamp look.
  if (!intentHeld(tx) && releaseOwed(tx)) return readbackOn(tx) ? 'owed-on-air' : 'owed';
  if (readbackOn(tx)) return 'on-air';
  if (intentHeld(tx)) {
    if (!readbackSupported(tx)) return 'unconfirmed';
    // The readback was there and is now lost/expired while the key is
    // still held: no current observation and uncertain risk. Keep at
    // least the hollow unconfirmed lamp (the pre-feature fail-closed
    // reading) instead of falling back to dark `keying`. The initial
    // wait is distinct: its last observation still positively says
    // receive (`radioTx: 'off'`), so it stays `keying` unchanged.
    if (tx.radioTx === 'unknown' && tx.txRisk === 'uncertain') return 'unconfirmed';
    return 'keying';
  }
  return 'none';
}

/** The short unconfirmed-TX mark for text slots: the ticket's own wording. */
export const unconfirmedTxLabel = (): string => t('core.rxTx.rf.unconfirmedTx');

/**
 * MOR-6189 — the ONE key-availability rule, used by every key control
 * (RxTxSurface's PTT/latch key and, through `keyBlockedReasons` below,
 * every TUNE gate). The key is unavailable exactly when:
 *
 * - the snapshot is stale (`fresh: false` — the control socket is down, so
 *   no server truth backs a new key);
 * - a transmission is running — our own key or latch is still held (the
 *   `intentHeld` reading shared with `txClaim`, plus the
 *   `audio-start-pending` start of a momentary press); or
 * - the radio reports transmit (`readbackOn`, reason
 *   `radio-transmitting`, as before).
 *
 * A release that is only owed or unconfirmed — the releasing phase, a
 * failed release that still owes the release (`releaseRequired`), or an
 * uncertain RF reading with no key of ours outstanding — is NOT in this
 * list: the server admits the next key in all of those states, and a
 * missing confirmation of a release must never block a key (the product
 * owner's rule). The owed/unconfirmed warnings and lamps (`txClaim`) are
 * unaffected; the antenna switch gate is a separate, stricter gate and
 * keeps requiring a provably idle radio (`antennaSwitchBlocks`).
 */
export const keyUnavailable = (tx: TxAuthoritySnapshot): boolean =>
  tx.fresh === false || intentHeld(tx) || tx.phase === 'audio-start-pending' || readbackOn(tx);

/**
 * Reasons remain visible for operator context; the server performs admission
 * after this surface emits a typed intent.
 */
export function keyBlockedReasons(
  view: RadioViewModel, tx: TxAuthoritySnapshot,
): readonly KeyBlockedReason[] {
  const reasons: KeyBlockedReason[] = [];
  /** Two conditions can reach the same verdict (a confirmed-on risk and an
   *  observed `radioTx: 'on'` are one fact seen twice). The list is rendered
   *  as a KEYED each, so a repeat is not merely noise — it is a duplicate key. */
  const add = (reason: KeyBlockedReason): void => {
    if (!reasons.includes(reason)) reasons.push(reason);
  };
  // MOR-4433: a radio with no TX-target source (single transceiver, no
  // readable target — the sourceless class: G7250 and the sourceless-Yaesu
  // shape) projects `unsupported`, and an
  // unresolvable target must not block transmit-adjacent controls: there is
  // no source that a wait could resolve. Any other unknown reason (a source
  // exists but is unobserved, stale, or contradictory) still blocks.
  // No source (`unsupported`) is a target fact, permit-independent: the
  // target line stays suppressed for sourceless radios whatever the permit.
  // MOR-5396 (owner, 2026-12-07: «мы по идее не ограничиваем передачу.
  // Только само радио» — the app does not limit transmit, only the radio
  // does): the band table is INFORMATION and never blocks.
  // `txPermit` comes from a static, hand-written table per radio model that
  // carries no region, so a wrong guess must not refuse TUNE or any other
  // transmit-side action. Whatever the permit reads (denied, unconfigured
  // table, unknown target), no `tx-permit-*` reason is added here. The two
  // codes stay in the vocabulary because it is typed over
  // `KEY_BLOCKED_REASON_CODES`; the fact itself is still stated by the band
  // readout (`BandSurface.svelte`).
  const targetUnsupported =
    view.txTarget.status === 'unknown' && view.txTarget.reason === 'unsupported';
  if (view.txTarget.status !== 'known' && !targetUnsupported) add('tx-target-unknown');
  // MOR-6189: from here on the list is the ONE key rule (`keyUnavailable`
  // above) spoken in the reason vocabulary — no second table. A release
  // that is only owed or unconfirmed (the releasing phase, a failed
  // release that still owes the release, an uncertain RF reading with no
  // key of ours outstanding) never blocks the key: the server admits the
  // next key in all of those states, and a missing confirmation of a
  // release must never block one. A fault no longer names a block either —
  // the fault line above still carries it, word for word.
  // A stale projection keeps its fail-closed reading as `rf-state-unknown`:
  // while the control socket is down the RF state is unverified, so the
  // TUNE gate here stays closed exactly as it did when the stale snapshot
  // projected `radioTx: 'unknown'`.
  if (tx.fresh === false) add('rf-state-unknown');
  if (intentHeld(tx) || tx.phase === 'audio-start-pending') add('tx-busy');
  if (readbackOn(tx)) add('radio-transmitting');
  return reasons;
}

/** The view model's own disabled reasons that concern TX — scope/VFO reasons are not TX gates. */
export const txDisabledReasons = (view: RadioViewModel): readonly DisabledReason[] =>
  view.disabledReasons.filter((reason) => reason.field.startsWith('tx'));

/**
 * MOR-2705 — the view-model `disabledReasons` item text (the `viewBlocked`
 * list the surface renders next to the key-blocked list). A raw
 * `${field}: ${code}` pair never reaches the operator: every code resolves
 * to a plain catalog sentence, reusing the existing band/TX reason family
 * (`core.band.tx.reason.*`, used by `BandSurface.svelte`'s own denial
 * resolver) and the generic disabled-reason family (`core.disabledReason.*`,
 * used by `disabled-reason.ts`, `RfFrontEndInstrumentHost.svelte` and
 * `CwKeyerSurface.svelte`). Table over the full `DisabledReasonCode` union,
 * precisely the F4-per-code doctrine `TARGET_REASON_KEY` below applies; the
 * `data-reason`/`data-field` machine attributes on the list item stay.
 */
const VIEW_BLOCKED_KEY: Record<DisabledReasonCode, string> = {
  'out-of-band': 'core.band.tx.reason.outOfBand',
  'tx-target-unknown': 'core.band.tx.reason.targetUnknown',
  'capability-unavailable': 'core.band.tx.reason.rangesNotConfigured',
  'field-not-observed': 'core.disabledReason.unobserved',
  'mutually-exclusive-control': 'core.disabledReason.mutuallyExclusiveControl',
  'receiver-lacks-control': 'core.disabledReason.receiverLacksControl',
};
/** Resolves one view-model disabled reason to its operator-legible sentence
 *  in the active locale — fresh `t()` per call, exactly as `blockedLabel`. */
export const viewBlockedLabel = (item: DisabledReason): string => t(VIEW_BLOCKED_KEY[item.code]);

let sequence = 0;
/** Per-instance DOM id, so several mounted surfaces keep distinct aria targets. */
export const nextSurfaceId = (): string => `rx-tx-${++sequence}`;

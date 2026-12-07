/** Producer vocabulary: runtime/managed_tx_state.py: ManagedTxRefusalReason.
 * Keep received codes as strings, including unknown codes, for support reports.
 */
export function managedTxRefusalToastCode(code: string): string {
  switch (code) {
    case 'tx_held_by_other': return 'txHeldByOther';
    case 'release_in_progress': return 'txReleaseInProgress';
    case 'authority_unavailable': return 'txAuthorityUnavailable';
    case 'read_only': return 'txReadOnly';
    case 'controller_refused': return 'txControllerRefused';
    case 'radio_refused': return 'txRadioRefused';
    case 'controller_tx_unsupported': return 'txPressToTalkRequired';
    default: return 'txStartRefused';
  }
}

export type ManagedTransmitIntent = { kind: 'rx' } | { kind: 'transmit' } | { kind: 'ptt'; owner: string };
/** MOR-5433: the profile-declared TX-readback capability, carried inside
 *  `managedTransmit` (round 4) — never inside `txObservation`, which keeps
 *  exactly its pre-feature shape so a tab opened before a server upgrade
 *  (validating that block with an exact key set) still accepts snapshots.
 *  A radio without it never reports TX state, so its key renders as
 *  unconfirmed, never as bare "TX". */
export type TxReadbackSupport = 'supported' | 'unsupported';
export type ManagedTransmitDocument = Readonly<{ schemaVersion: 1; sampledAt: string; managedTransmit: { status: 'available'; intent: ManagedTransmitIntent; releaseRequired: boolean; lastError: string | null; notice?: string | null; txReadback?: TxReadbackSupport; lastActuation: { operation: 'ptt_on' | 'transmit_on' | 'force_receive'; result: 'accepted' | 'rejected' | 'uncertain'; attemptId: string } | null; abortErrors: readonly { operation: 'stop_cw' | 'stop_tune'; error: string }[]; tot: { configuredSeconds: number | null; active: boolean; remainingMs: number | null; expiresAt: string | null } } | { status: 'unavailable'; reason: 'authority_not_composed'; txReadback?: TxReadbackSupport }; txObservation: { observedPtt: 'on' | 'off' | 'unknown' } }>;

const record = (value: unknown, path: string): Record<string, unknown> => { if (!value || typeof value !== 'object' || Array.isArray(value)) throw new TypeError(`Invalid managed transmit payload at ${path}`); return value as Record<string, unknown>; };
// MOR-4978 round 2 / MOR-5433 round 4 (receivers tolerate the unknown): the
// server may add keys to any block of this document — a new diagnostic next
// to `lastError`, a new field in `txObservation`, and so on. Required keys
// must still be present and well-typed, but unknown extras are SKIPPED
// rather than failing the whole snapshot. Every block below therefore uses
// `required`, never an exact key set.
const required = (value: Record<string, unknown>, keys: readonly string[], path: string) => { for (const key of keys) { if (!(key in value)) throw new TypeError(`Invalid managed transmit payload at ${path}`); } };
const string = (v: unknown, p: string) => { if (typeof v !== 'string') throw new TypeError(`Invalid managed transmit payload at ${p}`); return v; };
const finite = (v: unknown, p: string) => { if (typeof v !== 'number' || !Number.isFinite(v)) throw new TypeError(`Invalid managed transmit payload at ${p}`); return v; };

export function validateManagedTransmitDocument(value: unknown): ManagedTransmitDocument {
  const root = record(value, '$'); required(root, ['schemaVersion', 'sampledAt', 'managedTransmit', 'txObservation'], '$'); if (root.schemaVersion !== 1) throw new TypeError('Invalid managed transmit payload at $.schemaVersion'); string(root.sampledAt, '$.sampledAt');
  const observation = record(root.txObservation, '$.txObservation'); required(observation, ['observedPtt'], '$.txObservation'); if (!['on', 'off', 'unknown'].includes(string(observation.observedPtt, '$.txObservation.observedPtt'))) throw new TypeError('Invalid managed transmit payload at $.txObservation.observedPtt');
  const managed = record(root.managedTransmit, '$.managedTransmit');
  // MOR-5433 round 4: the readback capability lives in this block. An older
  // server predates it — absent reads as `supported`, the previous
  // behaviour, never as a failure of the whole snapshot. Present but
  // malformed still rejects.
  if (managed.txReadback === undefined) managed.txReadback = 'supported';
  else if (!['supported', 'unsupported'].includes(string(managed.txReadback, '$.managedTransmit.txReadback'))) throw new TypeError('Invalid managed transmit payload at $.managedTransmit.txReadback');
  if (managed.status === 'unavailable') { required(managed, ['status', 'reason'], '$.managedTransmit'); if (managed.reason !== 'authority_not_composed') throw new TypeError('Invalid managed transmit payload at $.managedTransmit.reason'); return value as ManagedTransmitDocument; }
  required(managed, ['status', 'intent', 'releaseRequired', 'lastError', 'lastActuation', 'abortErrors', 'tot'], '$.managedTransmit'); if (managed.status !== 'available' || typeof managed.releaseRequired !== 'boolean' || !(managed.lastError === null || typeof managed.lastError === 'string') || !(managed.notice === undefined || managed.notice === null || typeof managed.notice === 'string')) throw new TypeError('Invalid managed transmit payload at $.managedTransmit'); if (managed.notice === undefined) managed.notice = null;
  const intent = record(managed.intent, '$.managedTransmit.intent'); if (intent.kind === 'ptt') { required(intent, ['kind', 'owner'], '$.managedTransmit.intent'); if (!string(intent.owner, '$.managedTransmit.intent.owner')) throw new TypeError('Invalid managed transmit payload at $.managedTransmit.intent.owner'); } else { required(intent, ['kind'], '$.managedTransmit.intent'); if (!['rx', 'transmit'].includes(string(intent.kind, '$.managedTransmit.intent.kind'))) throw new TypeError('Invalid managed transmit payload at $.managedTransmit.intent.kind'); }
  if (managed.lastActuation !== null) { const actuation = record(managed.lastActuation, '$.managedTransmit.lastActuation'); required(actuation, ['operation', 'result', 'attemptId'], '$.managedTransmit.lastActuation'); if (!['ptt_on', 'transmit_on', 'force_receive'].includes(string(actuation.operation, '$.managedTransmit.lastActuation.operation')) || !['accepted', 'rejected', 'uncertain'].includes(string(actuation.result, '$.managedTransmit.lastActuation.result'))) throw new TypeError('Invalid managed transmit payload at $.managedTransmit.lastActuation'); string(actuation.attemptId, '$.managedTransmit.lastActuation.attemptId'); }
  if (!Array.isArray(managed.abortErrors)) throw new TypeError('Invalid managed transmit payload at $.managedTransmit.abortErrors'); managed.abortErrors.forEach((item, index) => { const error = record(item, `$.managedTransmit.abortErrors[${index}]`); required(error, ['operation', 'error'], `$.managedTransmit.abortErrors[${index}]`); if (!['stop_cw', 'stop_tune'].includes(string(error.operation, `$.managedTransmit.abortErrors[${index}].operation`))) throw new TypeError(`Invalid managed transmit payload at $.managedTransmit.abortErrors[${index}].operation`); string(error.error, `$.managedTransmit.abortErrors[${index}].error`); });
  const tot = record(managed.tot, '$.managedTransmit.tot'); required(tot, ['configuredSeconds', 'active', 'remainingMs', 'expiresAt'], '$.managedTransmit.tot'); if (typeof tot.active !== 'boolean' || !(tot.configuredSeconds === null || finite(tot.configuredSeconds, '$.managedTransmit.tot.configuredSeconds') > 0) || !(tot.remainingMs === null || (Number.isInteger(tot.remainingMs) && finite(tot.remainingMs, '$.managedTransmit.tot.remainingMs') >= 0)) || !(tot.expiresAt === null || typeof tot.expiresAt === 'string')) throw new TypeError('Invalid managed transmit payload at $.managedTransmit.tot'); if (tot.active !== (tot.remainingMs !== null)) throw new TypeError('Invalid managed transmit payload at $.managedTransmit.tot.active');
  return value as ManagedTransmitDocument;
}

import { ManagedTransmitClient } from '../transport/managed-transmit-client';
import { startManagedTransmitCountdown, readManagedTransmitCountdown, type ManagedTransmitCountdown } from '../runtime/managed-transmit-countdown';
import type { ManagedTransmitDocument } from '../types/managed-transmit';
let document = $state<ManagedTransmitDocument | null>(null); let countdown = $state<ManagedTransmitCountdown | null>(null); let stale = $state(true);
let invalidationRevision = 0;
let refreshRevision = 0;
let appliedRevision = 0;
// MOR-6705: documents applied from this page's own requests (refresh and
// setTot responses) — never from server events, which can predate the key
// or stop they would be read as answering.
let ownReadRevision = 0;
const clock = () => globalThis.performance.now();
const contextIsCurrent = (revision: number): boolean => revision === invalidationRevision;
const applyManagedTransmitSnapshot = (value: ManagedTransmitDocument, receivedAt = clock()): void => {
  document = value;
  appliedRevision += 1;
  const tot = value.managedTransmit.status === 'available' ? value.managedTransmit.tot : null;
  countdown = tot === null || tot.remainingMs === null
    ? null
    : startManagedTransmitCountdown(tot.remainingMs, receivedAt);
  stale = value.managedTransmit.status !== 'available';
};
export function managedTransmitSnapshot(): ManagedTransmitDocument | null { return document; }
export function managedTransmitIsStale(): boolean { return stale; }
export function managedTransmitAppliedRevision(): number { return appliedRevision; }
export function managedTransmitOwnReadRevision(): number { return ownReadRevision; }
export function managedTransmitRemainingMs(now = clock()): number | null { return !stale && countdown ? readManagedTransmitCountdown(countdown, now) : null; }
const receiveDocument = (value: ManagedTransmitDocument, receivedAt: number): boolean => {
  if (document !== null && Date.parse(value.sampledAt) < Date.parse(document.sampledAt)) return false;
  applyManagedTransmitSnapshot(value, receivedAt);
  return true;
};
// The page's own readback: applying it advances the own-read revision.
export function receiveManagedTransmitSnapshot(value: ManagedTransmitDocument, receivedAt = clock()): void {
  if (receiveDocument(value, receivedAt)) ownReadRevision += 1;
}
// A server event document: same sampledAt rule, same store, but never this
// page's readback, so the own-read revision does not advance.
export function receiveManagedTransmitEvent(value: ManagedTransmitDocument, receivedAt = clock()): void {
  receiveDocument(value, receivedAt);
}
export function invalidateManagedTransmit(): void {
  invalidationRevision++;
  refreshRevision++;
  stale = true;
  countdown = null;
}
export async function refreshManagedTransmit(
  client: Pick<ManagedTransmitClient, 'snapshot'> = new ManagedTransmitClient(),
): Promise<void> {
  const invalidationAtStart = invalidationRevision;
  const refresh = ++refreshRevision;
  let value: ManagedTransmitDocument;
  try {
    value = await client.snapshot();
  } catch {
    if (refresh !== refreshRevision || !contextIsCurrent(invalidationAtStart)) return;
    invalidateManagedTransmit();
    return;
  }
  if (refresh !== refreshRevision || !contextIsCurrent(invalidationAtStart)) return;
  receiveManagedTransmitSnapshot(value);
}
export async function submitManagedTransmit(operation: 'transmit_on' | 'force_off', client = new ManagedTransmitClient()): Promise<'accepted' | 'rejected'> { const outcome = await client.command(operation); await refreshManagedTransmit(client); return outcome; }
export async function setManagedTransmitTot(
  configuredSeconds: number | null,
  client: Pick<ManagedTransmitClient, 'setTot'> = new ManagedTransmitClient(),
): Promise<void> {
  const invalidationAtStart = invalidationRevision;
  try {
    const value = await client.setTot(configuredSeconds);
    if (!contextIsCurrent(invalidationAtStart)) return;
    receiveManagedTransmitSnapshot(value);
  } catch (error) {
    if (!contextIsCurrent(invalidationAtStart)) return;
    invalidateManagedTransmit();
    throw error;
  }
}

/**
 * MOR-5433 round 4 — old tabs and the managed-transmit document shape.
 *
 * A tab opened before a server upgrade carries origin/main's validator,
 * whose `txObservation` check is an EXACT key set (`exact(['observedPtt'])`).
 * The new producer must therefore keep `txObservation` exactly as on main
 * and carry the readback capability inside `managedTransmit` (validated
 * with `required`, so extra keys are tolerated). The new validator, in
 * turn, must SKIP unknown keys in every block of this document that may
 * grow, not reject the snapshot.
 */
import { describe, expect, it } from 'vitest';
import { validateManagedTransmitDocument } from '../managed-transmit';

/** The document the NEW producer (`web/managed_tx_view.py`) builds. */
const newProducerDocument = () => ({
  schemaVersion: 1,
  sampledAt: '2026-09-04T00:00:00.000Z',
  managedTransmit: {
    status: 'available',
    intent: { kind: 'rx' },
    releaseRequired: false,
    lastError: null,
    notice: null,
    txReadback: 'unsupported',
    lastActuation: null,
    abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
  },
  txObservation: { observedPtt: 'off' },
});

/** origin/main's strict rule for `txObservation`, verbatim in effect. */
const oldTabExact = (value: Record<string, unknown>, keys: readonly string[]): void => {
  if (Object.keys(value).some((key) => !keys.includes(key)) || keys.some((key) => !(key in value))) {
    throw new TypeError('Invalid managed transmit payload');
  }
};

describe('managed-transmit document across a server upgrade (MOR-5433 round 4)', () => {
  it("the new producer's document passes origin/main's strict txObservation shape", () => {
    const document = newProducerDocument();
    expect(Object.keys(document.txObservation)).toEqual(['observedPtt']);
    expect(() => oldTabExact(document.txObservation, ['observedPtt'])).not.toThrow();
    // ...and the whole document passes the old tab's rule for every block
    // the old validator checked exactly, because no new key leaked into a
    // block the old tab validates with an exact set inside `txObservation`.
    expect(document.managedTransmit.txReadback).toBe('unsupported');
  });

  it("the old tab's validator rule would have rejected the round-2 shape (the bug this fixes)", () => {
    const round2 = { observedPtt: 'off', txReadback: 'supported' };
    expect(() => oldTabExact(round2, ['observedPtt'])).toThrow();
  });

  it('the new validator reads txReadback from managedTransmit', () => {
    const validated = validateManagedTransmitDocument(newProducerDocument());
    if (validated.managedTransmit.status !== 'available') throw new Error('expected available');
    expect(validated.managedTransmit.txReadback).toBe('unsupported');
    expect(validated.txObservation).toEqual({ observedPtt: 'off' });
  });

  it('the new validator SKIPS unknown keys in every growable block', () => {
    const document = newProducerDocument() as Record<string, any>;
    document.futureRootKey = { anything: true };
    document.txObservation.futureObservationKey = 'x';
    document.managedTransmit.futureManagedKey = 1;
    document.managedTransmit.intent.futureIntentKey = 2;
    document.managedTransmit.tot.futureTotKey = 3;
    document.managedTransmit.lastActuation = {
      operation: 'ptt_on', result: 'accepted', attemptId: 'a1', futureActuationKey: 4,
    };
    document.managedTransmit.abortErrors = [
      { operation: 'stop_cw', error: 'boom', futureAbortKey: 5 },
    ];
    expect(() => validateManagedTransmitDocument(document)).not.toThrow();
    const validated = validateManagedTransmitDocument(document);
    if (validated.managedTransmit.status !== 'available') throw new Error('expected available');
    expect(validated.managedTransmit.txReadback).toBe('unsupported');
  });

  it('the new validator still rejects a malformed txReadback and a missing observedPtt', () => {
    const bad = newProducerDocument() as Record<string, any>;
    bad.managedTransmit.txReadback = 'sometimes';
    expect(() => validateManagedTransmitDocument(bad)).toThrow('$.managedTransmit.txReadback');
    const missing = newProducerDocument() as Record<string, any>;
    delete missing.txObservation.observedPtt;
    expect(() => validateManagedTransmitDocument(missing)).toThrow('$.txObservation');
  });

  it('an older server document without txReadback reads as supported', () => {
    const old = newProducerDocument() as Record<string, any>;
    delete old.managedTransmit.txReadback;
    const validated = validateManagedTransmitDocument(old);
    if (validated.managedTransmit.status !== 'available') throw new Error('expected available');
    expect(validated.managedTransmit.txReadback).toBe('supported');
  });

  it('the unavailable shape carries the capability inside managedTransmit too', () => {
    const validated = validateManagedTransmitDocument({
      schemaVersion: 1,
      sampledAt: '2026-09-04T00:00:00.000Z',
      managedTransmit: { status: 'unavailable', reason: 'authority_not_composed', txReadback: 'unsupported' },
      txObservation: { observedPtt: 'unknown' },
    });
    if (validated.managedTransmit.status !== 'unavailable') throw new Error('expected unavailable');
    expect(validated.managedTransmit.txReadback).toBe('unsupported');
  });
});

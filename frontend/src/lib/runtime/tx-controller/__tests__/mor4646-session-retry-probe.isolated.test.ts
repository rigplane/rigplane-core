import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ManagedTransmitDocument, ManagedTransmitIntent } from '$lib/types/managed-transmit';

// MOR-4646 round 2: the probe the managed-TX browser dependencies hand to
// the controller client's session-retry tick. The tick's mechanics are
// pinned in transport/__tests__ (controller-client and ws-client); here the
// READING is pinned: one existing state — the managed-transmit projection
// the controller publishes, plus the MOR-5766 key claim — never a second
// one.
const h = vi.hoisted(() => ({
  document: null as ManagedTransmitDocument | null,
  stale: true,
  appliedRevision: 0,
}));

vi.mock('$lib/stores/managed-transmit.svelte', () => ({
  managedTransmitSnapshot: () => h.document,
  managedTransmitIsStale: () => h.stale,
  managedTransmitRemainingMs: () => null,
  refreshManagedTransmit: vi.fn(async () => {}),
  invalidateManagedTransmit: vi.fn(),
  submitManagedTransmit: vi.fn(async () => 'accepted' as const),
  setManagedTransmitTot: vi.fn(async () => {}),
  managedTransmitAppliedRevision: () => h.appliedRevision,
}));
vi.mock('$lib/types/protocol', () => ({ makeCommandId: () => 'cmd-1' }));
vi.mock('$lib/runtime/adapters/tx-adapter', () => ({
  getTxAudioControl: () => ({
    onTxAudioDied: () => () => {},
    startManagedTx: async () => null,
    stopLocalAudio: () => {},
  }),
}));
vi.mock('$lib/transport/ws-client', () => ({
  sendCommand: vi.fn(() => true),
  emitLocalNotification: vi.fn(),
  onCommandDelivery: () => () => {},
  onControlSessionTransition: () => () => {},
  onMessage: () => () => {},
  getControlSession: () => ({ state: 'connected' as const, epoch: 1 }),
}));

import { createManagedBrowserDependencies } from '../browser-dependencies';
import { controllerClient } from '$lib/transport/controller-client';

function document(overrides: {
  intent?: 'rx' | 'ptt' | 'transmit';
  releaseRequired?: boolean;
  observedPtt?: 'on' | 'off' | 'unknown';
} = {}): ManagedTransmitDocument {
  const kind = overrides.intent ?? 'rx';
  const intent: ManagedTransmitIntent = kind === 'ptt'
    ? { kind: 'ptt', owner: 'another-page' }
    : kind === 'transmit' ? { kind: 'transmit' } : { kind: 'rx' };
  return {
    schemaVersion: 1,
    sampledAt: '2026-12-24T12:00:00Z',
    managedTransmit: {
      status: 'available',
      intent,
      releaseRequired: overrides.releaseRequired ?? false,
      lastError: null,
      lastActuation: null,
      abortErrors: [],
      tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
    },
    txObservation: { observedPtt: overrides.observedPtt ?? 'off' },
  };
}

describe('the transmission probe handed to the session-retry tick (MOR-4646 round 2)', () => {
  beforeEach(() => {
    h.document = null;
    h.stale = true;
    h.appliedRevision = 0;
  });

  it('reads a transmission as in play — running, starting, owed, foreign, or the page’s own press — and is cleared on dispose', () => {
    const registration = vi.spyOn(controllerClient, 'setTransmissionProbe');
    const browser = createManagedBrowserDependencies();
    expect(registration).toHaveBeenCalledTimes(1);
    const probe = registration.mock.calls[0]![0]!;
    try {
      // No document and no claim: nothing is in play.
      expect(probe()).toBe(false);
      // A locked (latched) transmission observed on the air: running.
      h.stale = false;
      h.document = document({ intent: 'transmit', observedPtt: 'on' });
      expect(probe()).toBe(true);
      // A locked transmission the readback has not confirmed yet: starting.
      h.document = document({ intent: 'transmit', observedPtt: 'unknown' });
      expect(probe()).toBe(true);
      // A held PTT: running.
      h.document = document({ intent: 'ptt', observedPtt: 'on' });
      expect(probe()).toBe(true);
      // Another program keyed the radio: no managed intent, observed on.
      h.document = document({ intent: 'rx', observedPtt: 'on' });
      expect(probe()).toBe(true);
      // A release still owed.
      h.document = document({ intent: 'rx', releaseRequired: true, observedPtt: 'off' });
      expect(probe()).toBe(true);
      // Plain verified receive: nothing is in play.
      h.document = document({});
      expect(probe()).toBe(false);
      // The page's own press counts from the key going out, not only from
      // the station's answer — even against a fresh receive document, which
      // the projection deliberately reads by its own facts alone. The
      // MOR-5766 key claim (armed by the controller before every own key,
      // ptt_on and transmit_on alike) carries this window.
      browser.dependencies.noteKeySent?.();
      expect(probe()).toBe(true);
      browser.dependencies.clearKeyClaim?.();
      expect(probe()).toBe(false);
      // Over a reconnect gap (stale document) the last truth still counts:
      // keyed or owed stays in play, a verified receive does not.
      h.stale = true;
      h.document = document({ intent: 'ptt', observedPtt: 'on' });
      expect(probe()).toBe(true);
      h.document = document({});
      expect(probe()).toBe(false);
    } finally {
      browser.dispose();
    }
    expect(registration).toHaveBeenLastCalledWith(null);
    registration.mockRestore();
  });
});

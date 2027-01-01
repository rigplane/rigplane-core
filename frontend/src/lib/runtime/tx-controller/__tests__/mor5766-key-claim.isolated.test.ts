/**
 * MOR-5766 second pass, faults 1/2/4/5: the page-key claim through the REAL
 * `createManagedBrowserDependencies` snapshot (which owns the claim) and the
 * REAL `ManagedTxController`, as browser-dependencies.isolated.test.ts does.
 * Faked: only the store module (a controllable document), the WS transport,
 * the microphone and the HTTP submit answers. No fake claim logic: the
 * answered-gate, the refusal question and the projection all run for real.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { CommandDeliveryEvent } from '$lib/transport/ws-client';

type DocInput = {
  intent?: 'rx' | 'ptt' | 'transmit';
  observedPtt?: 'off' | 'on' | 'unknown';
  txReadback?: 'supported' | 'unsupported';
  releaseRequired?: boolean;
};

type StoreDoc = {
  schemaVersion: 1;
  sampledAt: string;
  managedTransmit: {
    status: 'available';
    intent: { kind: 'rx' } | { kind: 'ptt'; owner: string } | { kind: 'transmit' };
    releaseRequired: boolean;
    lastError: null;
    notice: null;
    txReadback: 'supported' | 'unsupported';
    lastActuation: null;
    abortErrors: [];
    tot: { configuredSeconds: null; active: false; remainingMs: null; expiresAt: null };
  };
  txObservation: { observedPtt: 'off' | 'on' | 'unknown' };
};

const h = vi.hoisted(() => ({
  deliveries: new Set<(event: CommandDeliveryEvent) => void>(),
  sessions: new Set<(event: { state: string; epoch: number }) => void>(),
  messages: new Set<(message: { type?: string; name?: string }) => void>(),
  sessionState: 'disconnected' as 'disconnected' | 'connected',
  send: vi.fn((_name: string, _params: Record<string, unknown>, _id?: string) => true),
  notify: vi.fn(),
  start: vi.fn(async (): Promise<string | null> => null),
  stop: vi.fn(),
  setTot: vi.fn(async () => {}),
  httpSubmit: vi.fn(
    async (_operation: 'transmit_on' | 'force_off'): Promise<'accepted' | 'rejected'> => 'accepted',
  ),
  doc: null as StoreDoc | null,
  pendingDoc: null as StoreDoc | null,
  stale: true,
  revision: 0,
  pttCommandId: null as string | null,
}));

const applyPendingDoc = (): void => {
  if (h.pendingDoc !== null) {
    h.doc = h.pendingDoc;
    h.pendingDoc = null;
  }
  h.stale = false;
  h.revision += 1;
};

vi.mock('$lib/stores/managed-transmit.svelte', () => ({
  managedTransmitSnapshot: () => h.doc,
  managedTransmitIsStale: () => h.stale,
  managedTransmitRemainingMs: () => null,
  refreshManagedTransmit: vi.fn(async () => {
    applyPendingDoc();
  }),
  invalidateManagedTransmit: vi.fn(() => {
    h.stale = true;
  }),
  submitManagedTransmit: h.httpSubmit,
  setManagedTransmitTot: h.setTot,
  managedTransmitAppliedRevision: () => h.revision,
}));
vi.mock('$lib/types/protocol', () => ({ makeCommandId: () => 'cmd-1' }));
vi.mock('$lib/runtime/adapters/tx-adapter', () => ({
  getTxAudioControl: () => ({
    onTxAudioDied: () => () => {},
    startManagedTx: h.start,
    stopLocalAudio: h.stop,
  }),
}));
vi.mock('$lib/transport/ws-client', () => ({
  sendCommand: h.send,
  emitLocalNotification: h.notify,
  onCommandDelivery: (fn: (event: CommandDeliveryEvent) => void) => {
    h.deliveries.add(fn);
    return () => h.deliveries.delete(fn);
  },
  onControlSessionTransition: (fn: (event: { state: string; epoch: number }) => void) => {
    h.sessions.add(fn);
    return () => h.sessions.delete(fn);
  },
  onMessage: (fn: (message: { type?: string; name?: string }) => void) => {
    h.messages.add(fn);
    return () => h.messages.delete(fn);
  },
  getControlSession: () => ({ state: h.sessionState, epoch: 4 }),
}));

import { createManagedBrowserDependencies } from '../browser-dependencies';
import { ManagedTxController } from '../managed-controller';
import { ManagedTransmitError } from '$lib/transport/managed-transmit-client';
import { txClaim } from '../../../../semantic/rx-tx-surface';

function makeDoc(input: DocInput = {}): StoreDoc {
  return {
    schemaVersion: 1 as const,
    sampledAt: '2026-12-24T00:00:00.000Z',
    managedTransmit: {
      status: 'available' as const,
      intent: input.intent === 'ptt'
        ? { kind: 'ptt' as const, owner: 'mor5766-test' }
        : input.intent === 'transmit'
          ? { kind: 'transmit' as const }
          : { kind: 'rx' as const },
      releaseRequired: input.releaseRequired ?? false,
      lastError: null,
      notice: null,
      txReadback: input.txReadback ?? ('supported' as const),
      lastActuation: null,
      abortErrors: [],
      tot: {
        configuredSeconds: null,
        active: false as const,
        remainingMs: null,
        expiresAt: null,
      },
    },
    txObservation: { observedPtt: input.observedPtt ?? ('off' as const) },
  };
}

async function flush(steps = 40) {
  for (let i = 0; i < steps; i += 1) await Promise.resolve();
}

const emitDelivery = (kind: CommandDeliveryEvent['kind']) => {
  const commandId = h.pttCommandId ?? 'cmd-1';
  [...h.deliveries].forEach((fn) => fn({ commandId, kind, originalEpoch: 4, eventEpoch: 4 }));
};

function createRig() {
  const browser = createManagedBrowserDependencies();
  const controller = new ManagedTxController(browser.dependencies);
  return {
    browser,
    controller,
    snapshot: () => controller.snapshot(),
    /** A server truth the next refresh applies. */
    stageDoc: (input: DocInput = {}) => {
      h.pendingDoc = makeDoc(input);
    },
    /** A server truth applied at once, as if a refresh just landed. */
    applyDoc: (input: DocInput = {}) => {
      h.doc = makeDoc(input);
      h.stale = false;
      h.revision += 1;
    },
    refreshWith: async (input: DocInput = {}) => {
      h.pendingDoc = makeDoc(input);
      await controller.refresh();
    },
    goStale: () => {
      controller.invalidate();
    },
    answerPtt: (kind: CommandDeliveryEvent['kind']) => {
      emitDelivery(kind);
    },
    dispose: () => {
      controller.dispose();
      browser.dispose();
    },
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  h.deliveries.clear();
  h.sessions.clear();
  h.messages.clear();
  h.sessionState = 'disconnected';
  h.send.mockReset().mockImplementation((_name, _params, id) => {
    h.pttCommandId = id ?? null;
    return true;
  });
  h.notify.mockClear();
  h.start.mockClear();
  h.stop.mockClear();
  h.setTot.mockClear();
  h.httpSubmit.mockReset().mockResolvedValue('accepted');
  h.doc = null;
  h.pendingDoc = null;
  h.stale = true;
  h.revision = 0;
  h.pttCommandId = null;
});

afterEach(() => {
  vi.useRealTimers();
});

describe('MOR-5766 key claim through the real browser dependencies', () => {
  it('1/2. a sent ptt key reads uncertain while stale; a pre-answer receive does not end it', async () => {
    const rig = createRig();
    try {
      rig.applyDoc({});
      await rig.controller.refresh();

      rig.controller.pttOn();
      await flush();
      expect(h.send).toHaveBeenCalledWith('ptt_on', {}, 'cmd-1');

      // The command is on its way, reads are lost: uncertain lamp and UNKEY.
      rig.goStale();
      expect(rig.snapshot().txRisk).toBe('uncertain');
      expect(txClaim(rig.snapshot())).toBe('owed');

      // A positive receive that lands before the answer must not end it.
      rig.applyDoc({});
      await rig.controller.refresh();
      rig.goStale();
      expect(rig.snapshot().txRisk).toBe('uncertain');

      // The answer arms the ending; a receive applied after it ends the claim.
      rig.stageDoc({ intent: 'ptt', observedPtt: 'on', releaseRequired: true });
      rig.answerPtt('response-ok');
      await flush();
      await rig.refreshWith({});
      rig.goStale();
      expect(rig.snapshot().txRisk).toBe('none');
      expect(txClaim(rig.snapshot())).toBe('none');
    } finally {
      rig.dispose();
    }
  });

  it('2. a refused ptt key (response-error) leaves no claim', async () => {
    const rig = createRig();
    try {
      rig.applyDoc({});
      await rig.controller.refresh();

      rig.controller.pttOn();
      await flush();
      rig.answerPtt('response-error');
      await flush();

      rig.goStale();
      expect(rig.snapshot().txRisk).toBe('none');
      expect(txClaim(rig.snapshot())).toBe('none');
    } finally {
      rig.dispose();
    }
  });

  it('4. a fresh receive with unsupported readback ends the claim after the answer', async () => {
    const rig = createRig();
    try {
      rig.applyDoc({ txReadback: 'unsupported', observedPtt: 'unknown' });
      await rig.controller.refresh();

      rig.controller.pttOn();
      await flush();
      rig.stageDoc({ intent: 'ptt', observedPtt: 'unknown', txReadback: 'unsupported', releaseRequired: true });
      rig.answerPtt('response-ok');
      await flush();

      // Never observes 'off': the fresh receive with no release owed ends it.
      await rig.refreshWith({ txReadback: 'unsupported', observedPtt: 'unknown' });
      rig.goStale();
      expect(rig.snapshot().txRisk).toBe('none');
      expect(txClaim(rig.snapshot())).toBe('none');
    } finally {
      rig.dispose();
    }
  });

  it('5. a sent key with its answers lost reads uncertain, never confirmed', async () => {
    const rig = createRig();
    try {
      // MOR-7129: the press itself needs a fresh snapshot; the claim below
      // is about what the page reads once the answers stop coming.
      rig.applyDoc({});
      await rig.controller.refresh();
      rig.controller.pttOn();
      await flush();
      rig.goStale();

      const state = rig.snapshot();
      expect(state.fresh).toBe(false);
      expect(state.radioTx).toBe('unknown');
      expect(state.txRisk).toBe('uncertain');
      expect(txClaim(state)).toBe('owed');
    } finally {
      rig.dispose();
    }
  });

  it('3. a late transmit_on the station refused (403) sends no stop', async () => {
    const rig = createRig();
    try {
      rig.applyDoc({});
      await rig.controller.refresh();

      let rejectKey!: (error: unknown) => void;
      h.httpSubmit.mockImplementationOnce(
        () => new Promise<'accepted' | 'rejected'>((_resolve, reject) => { rejectKey = reject; }),
      );
      rig.controller.transmitOn();
      await flush();
      expect(h.httpSubmit).toHaveBeenCalledExactlyOnceWith('transmit_on');

      await rig.controller.forceOff();
      expect(h.httpSubmit).toHaveBeenCalledTimes(2);

      rejectKey(new ManagedTransmitError('radio_refused', 403));
      await flush();

      expect(h.httpSubmit).toHaveBeenCalledTimes(2);
      expect(h.httpSubmit.mock.calls).toEqual([['transmit_on'], ['force_off']]);
      expect(h.notify).not.toHaveBeenCalled();
    } finally {
      rig.dispose();
    }
  });

  it('3. a late transmit_on lost without a readable answer (network error) is stopped once', async () => {
    const rig = createRig();
    try {
      rig.applyDoc({});
      await rig.controller.refresh();

      let rejectKey!: (error: unknown) => void;
      h.httpSubmit.mockImplementationOnce(
        () => new Promise<'accepted' | 'rejected'>((_resolve, reject) => { rejectKey = reject; }),
      );
      rig.controller.transmitOn();
      await flush();

      await rig.controller.forceOff();

      rejectKey(new TypeError('network'));
      await flush();

      expect(h.httpSubmit.mock.calls).toEqual([['transmit_on'], ['force_off'], ['force_off']]);
      expect(h.notify).not.toHaveBeenCalled();
    } finally {
      rig.dispose();
    }
  });

  it('3. a late transmit_on lost at the proxy (504) keeps the claim', async () => {
    const rig = createRig();
    try {
      rig.applyDoc({});
      await rig.controller.refresh();

      let rejectKey!: (error: unknown) => void;
      h.httpSubmit.mockImplementationOnce(
        () => new Promise<'accepted' | 'rejected'>((_resolve, reject) => { rejectKey = reject; }),
      );
      rig.controller.transmitOn();
      await flush();

      await rig.controller.forceOff();

      rejectKey(new ManagedTransmitError('upstream_timeout', 504));
      await flush();

      expect(h.httpSubmit.mock.calls).toEqual([['transmit_on'], ['force_off'], ['force_off']]);
      rig.goStale();
      expect(rig.snapshot().txRisk).toBe('uncertain');
      expect(txClaim(rig.snapshot())).toBe('owed');
    } finally {
      rig.dispose();
    }
  });

  it('3. a late transmit_on denied below 500 (403) ends the claim', async () => {
    const rig = createRig();
    try {
      rig.applyDoc({});
      await rig.controller.refresh();

      let rejectKey!: (error: unknown) => void;
      h.httpSubmit.mockImplementationOnce(
        () => new Promise<'accepted' | 'rejected'>((_resolve, reject) => { rejectKey = reject; }),
      );
      rig.controller.transmitOn();
      await flush();

      await rig.controller.forceOff();

      rejectKey(new ManagedTransmitError('radio_refused', 403));
      await flush();

      expect(h.httpSubmit.mock.calls).toEqual([['transmit_on'], ['force_off']]);
      rig.goStale();
      expect(rig.snapshot().txRisk).toBe('none');
      expect(txClaim(rig.snapshot())).toBe('none');
    } finally {
      rig.dispose();
    }
  });
});

/**
 * Pool: `isolated` — module-scope `vi.mock` of `ws-client` and `tx-adapter`
 * for the real browser dependencies in the presentation-tick block.
 *
 * MOR-2551: the controller notifies subscribers only when the projected
 * managed-TX state differs in some field from the one it last delivered.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  ManagedTransmitDocument, ManagedTransmitIntent, TxReadbackSupport,
} from '$lib/types/managed-transmit';
import { validateManagedTransmitDocument } from '$lib/types/managed-transmit';
import { setRadioReady } from '$lib/stores/connection.svelte';
import {
  invalidateManagedTransmit, managedTransmitAppliedRevision, managedTransmitSnapshot, receiveManagedTransmitSnapshot,
} from '$lib/stores/managed-transmit.svelte';
import { createManagedBrowserDependencies } from '../browser-dependencies';
import { ManagedTxController } from '../managed-controller';
import { projectManagedTx, type ManagedTxState } from '../managed-state';
import { txClaim } from '../../../../semantic/rx-tx-surface';

const wsHarness = vi.hoisted(() => ({
  messages: new Set<(message: { type?: string; name?: string; data?: unknown }) => void>(),
  sessionState: 'connected' as 'connected' | 'disconnected',
  commands: [] as Array<{ operation: string; commandId: string }>,
  delivery: new Set<(event: { commandId: string; kind: string }) => void>(),
}));
vi.mock('$lib/transport/ws-client', () => ({
  sendCommand: (operation: string, _options: Record<string, unknown>, commandId: string) => {
    wsHarness.commands.push({ operation, commandId });
    return true;
  },
  onCommandDelivery: (handler: (event: { commandId: string; kind: string }) => void) => {
    wsHarness.delivery.add(handler);
    return () => { wsHarness.delivery.delete(handler); };
  },
  onControlSessionTransition: () => () => {},
  onMessage: (handler: (message: { type?: string; name?: string; data?: unknown }) => void) => {
    wsHarness.messages.add(handler);
    return () => { wsHarness.messages.delete(handler); };
  },
  getControlSession: () => ({ state: wsHarness.sessionState, epoch: 4 }),
}));
vi.mock('$lib/runtime/adapters/tx-adapter', () => ({ getTxAudioControl: () => ({
  onTxAudioDied: () => () => {},
  startManagedTx: async () => null,
  stopLocalAudio: () => {},
}) }));

type DocumentInput = {
  intent?: ManagedTransmitIntent; observedPtt?: 'on' | 'off' | 'unknown';
  releaseRequired?: boolean; lastError?: string | null;
  txReadback?: TxReadbackSupport;
  lastOperation?: 'ptt_on' | 'transmit_on' | 'force_receive';
  configuredSeconds?: number | null; remainingMs?: number | null;
};
let sampled = 0;
/** A new document object per call, with a strictly later `sampledAt` so the store accepts it. */
const document = (input: DocumentInput = {}): ManagedTransmitDocument => {
  const remainingMs = input.remainingMs ?? null;
  return {
    schemaVersion: 1,
    sampledAt: new Date(Date.UTC(2026, 8, 24, 0, 0, 0, ++sampled)).toISOString(),
    managedTransmit: {
      status: 'available', intent: input.intent ?? { kind: 'rx' },
      releaseRequired: input.releaseRequired ?? false, lastError: input.lastError ?? null,
      txReadback: input.txReadback,
      lastActuation: input.lastOperation === undefined
        ? null
        : { operation: input.lastOperation, result: 'accepted', attemptId: 'attempt-1' },
      abortErrors: [],
      tot: {
        configuredSeconds: input.configuredSeconds === undefined ? 180 : input.configuredSeconds,
        active: remainingMs !== null, remainingMs, expiresAt: null,
      },
    },
    txObservation: { observedPtt: input.observedPtt ?? 'off' },
  };
};
const PTT_ON: DocumentInput = {
  intent: { kind: 'ptt', owner: 'operator' }, observedPtt: 'on', releaseRequired: true,
  lastOperation: 'ptt_on',
};

type Server = { document: ManagedTransmitDocument; stale: boolean; remainingMs: number | null };
const server = (input: DocumentInput = {}, stale = false, remainingMs: number | null = null): Server => ({
  document: document(input), stale, remainingMs,
});
const project = (s: Server) => projectManagedTx(s.document, s.stale, s.remainingMs);

function rig(snapshot: () => ManagedTxState, invalidate: () => void = () => {}) {
  let refreshes = 0;
  const controller = new ManagedTxController({
    snapshot, invalidate,
    refresh: async () => { refreshes += 1; },
    sendPtt: async () => 'accepted', submit: async () => 'accepted', setTot: async () => {},
    startAudio: async () => null, stopLocalAudio: () => {}, onAudioDied: () => () => {},
  });
  const seen: ManagedTxState[] = [];
  controller.subscribe((state) => { seen.push(state); });
  return { controller, seen, refreshes: () => refreshes };
}

describe('managed TX controller publication (MOR-2551)', () => {
  it('after connect, equal canonical refreshes keep every GET and notify nobody', async () => {
    let s = server({}, true);
    const r = rig(() => project(s));
    s = server();
    await r.controller.refresh();
    expect(r.seen).toHaveLength(1);
    const delivered = r.seen[0];

    for (let push = 0; push < 5; push += 1) {
      s = server();
      await r.controller.refresh();
    }

    expect(r.refreshes()).toBe(6);
    expect(r.seen).toEqual([delivered]);
    expect(r.controller.snapshot()).toBe(delivered);
  });

  const BASE: ManagedTxState = {
    phase: 'idle', intent: null, radioTx: 'off', txRisk: 'none', fault: null, faultDetail: null,
    fresh: true, releaseRequired: false, configuredSeconds: 180, remainingMs: null,
    lastOperation: null,
  };
  // Typed `ManagedTxState`, so tsc requires a row for every field.
  const CHANGED: ManagedTxState = {
    phase: 'failed', intent: 'momentary', radioTx: 'on', txRisk: 'uncertain', fault: 'rejected',
    // `faultDetail` is typed `null`; the cast lets this row check that the comparison reads it.
    faultDetail: 'detail' as unknown as null,
    fresh: false, releaseRequired: true, configuredSeconds: 240, remainingMs: 900,
    lastOperation: 'ptt_on',
  };

  it.each(Object.keys(CHANGED) as Array<keyof ManagedTxState>)(
    'a change to %s alone notifies exactly once with the new value',
    async (field) => {
      expect(CHANGED[field]).not.toBe(BASE[field]);
      let current: ManagedTxState = { ...BASE };
      const r = rig(() => ({ ...current }));
      await r.controller.refresh();
      expect(r.seen).toEqual([]);

      current = { ...BASE, [field]: CHANGED[field] };
      await r.controller.refresh();
      await r.controller.refresh();

      expect(r.seen).toHaveLength(1);
      expect(r.seen[0][field]).toBe(CHANGED[field]);
      expect(r.seen[0]).toEqual(current);
      expect(r.controller.snapshot()).toBe(r.seen[0]);
    },
  );

  it.each<[string, () => Server, () => Server]>([
    ['PTT OFF -> ON', () => server(), () => server(PTT_ON)],
    ['PTT ON -> OFF', () => server(PTT_ON), () => server({ lastOperation: 'ptt_on' })],
    ['observed PTT OFF -> UNKNOWN', () => server(), () => server({ observedPtt: 'unknown' })],
    ['observed PTT UNKNOWN -> OFF', () => server({ observedPtt: 'unknown' }), () => server()],
    ['RX -> rejected fault', () => server(), () => server({ lastError: 'rejected' })],
    ['rejected fault -> RX', () => server({ lastError: 'rejected' }), () => server()],
    ['fresh -> stale', () => server(), () => server({}, true)],
    ['stale -> fresh', () => server({}, true), () => server()],
    ['TOT limit 180 s -> 240 s', () => server(), () => server({ configuredSeconds: 240 })],
    ['TOT limit 180 s -> disabled', () => server(), () => server({ configuredSeconds: null })],
    ['countdown 1000 ms -> 750 ms', () => server(PTT_ON, false, 1000), () => server(PTT_ON, false, 750)],
  ])('%s notifies exactly once', async (_name, from, to) => {
    let s = from();
    const r = rig(() => project(s));
    const before = r.controller.snapshot();

    s = to();
    await r.controller.refresh();
    s = to();
    await r.controller.refresh();

    expect(r.seen).toHaveLength(1);
    expect(r.seen[0]).not.toEqual(before);
    expect(r.seen[0]).toEqual(project(s));
  });

  it('provider or session invalidation notifies once; a repeated one notifies nobody', () => {
    const s = server();
    const r = rig(() => project(s), () => { s.stale = true; });

    r.controller.invalidate();
    r.controller.invalidate();

    expect(r.seen).toHaveLength(1);
    expect(r.seen[0]).toMatchObject({ fresh: false, radioTx: 'unknown' });
  });
});

describe('managed TX presentation tick with the real browser ticker and store (MOR-2551)', () => {
  let now = 0;
  let stop = () => {};
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    now = 10_000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    invalidateManagedTransmit();
  });
  afterEach(() => {
    stop();
    stop = () => {};
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  function start() {
    const browser = createManagedBrowserDependencies();
    const controller = new ManagedTxController(browser.dependencies);
    const seen: ManagedTxState[] = [];
    controller.subscribe((state) => { seen.push(state); });
    stop = () => { controller.dispose(); browser.dispose(); };
    return { controller, seen };
  }
  const receive = (input: DocumentInput) => {
    const revision = managedTransmitAppliedRevision();
    receiveManagedTransmitSnapshot(document(input));
    expect(managedTransmitAppliedRevision()).toBe(revision + 1);
  };
  const tick = (count: number) => {
    for (let i = 0; i < count; i += 1) {
      now += 250;
      vi.advanceTimersByTime(250);
    }
  };

  it('in RX without a countdown, ticks after the first fresh publication notify nobody', () => {
    const { controller, seen } = start();
    receive({});
    tick(1);
    expect(seen).toHaveLength(1);
    expect(seen[0]).toMatchObject({ fresh: true, radioTx: 'off', remainingMs: null });

    tick(40);

    expect(seen).toHaveLength(1);
    expect(controller.snapshot()).toBe(seen[0]);
  });

  it('an active countdown publishes on every tick until it reaches zero, then stops', () => {
    const { seen } = start();
    receive({ ...PTT_ON, remainingMs: 1000 });

    tick(12);

    expect(seen.map((state) => state.remainingMs)).toEqual([750, 500, 250, 0]);
  });

  // MOR-5457 producer-to-claim: the server document is the producer; this
  // stack (real store, real browser dependencies, real controller) is the
  // path it travels to the one shared claim every surface renders. When
  // the server closes the control socket while it reconnects the radio
  // after an uncertain release, the session loss invalidates the store —
  // the owed claim must survive, unverified and hollow, until a fresh
  // document from the new generation verifies RX.
  it('keeps the owed claim through a reconnect until the new generation verifies RX', () => {
    const { controller } = start();
    receive({ observedPtt: 'on', releaseRequired: true });
    tick(1);
    expect(controller.snapshot()).toMatchObject({ fresh: true, radioTx: 'on', releaseRequired: true });
    expect(txClaim(controller.snapshot())).toBe('owed-on-air');

    controller.invalidate();
    expect(controller.snapshot()).toMatchObject({ fresh: false, radioTx: 'unknown', releaseRequired: true });
    expect(txClaim(controller.snapshot())).toBe('owed');

    receive({ observedPtt: 'off', releaseRequired: false });
    tick(1);
    expect(controller.snapshot()).toMatchObject({ fresh: true, radioTx: 'off', releaseRequired: false });
    expect(txClaim(controller.snapshot())).toBe('none');
  });

  it('shows no claim through a reconnect while plain RX', () => {
    const { controller } = start();
    receive({});
    tick(1);
    expect(txClaim(controller.snapshot())).toBe('none');

    controller.invalidate();
    expect(controller.snapshot()).toMatchObject({ fresh: false, radioTx: 'unknown', releaseRequired: false });
    expect(txClaim(controller.snapshot())).toBe('none');
  });

  // MOR-5457 (review): a key is not a reconnect. The retained claim is
  // armed by the stale gap alone; armed by any keyed snapshot, it would
  // outlive an ordinary release that no readback confirms — for good on a
  // radio without TX readback — as a false "release owed" claim.
  it.each<[string, TxReadbackSupport | undefined]>([
    ['with TX readback', undefined],
    ['without TX readback', 'unsupported'],
  ])('an ordinary release leaves no claim on a radio %s', (_readback, txReadback) => {
    const { controller } = start();
    receive({ intent: { kind: 'ptt', owner: 'operator' }, observedPtt: 'unknown', releaseRequired: true, txReadback });
    tick(1);
    receive({ observedPtt: 'unknown', releaseRequired: false, txReadback });
    tick(1);
    expect(txClaim(controller.snapshot())).toBe('none');
  });

  // MOR-5457 (review): a radio without TX readback never observes RX, so
  // its fresh document settles the debt by its own stated facts. The gap
  // keeps the hollow claim there as on any radio, but the retained claim
  // alone must not keep a fresh debt-free document reading `owed`.
  it('after the gap a radio without TX readback reads its fresh debt-free document by its own facts, not by the retained claim', () => {
    const { controller } = start();
    receive({ intent: { kind: 'ptt', owner: 'operator' }, observedPtt: 'unknown', releaseRequired: true, txReadback: 'unsupported' });
    tick(1);
    controller.invalidate();
    expect(controller.snapshot()).toMatchObject({ fresh: false, radioTx: 'unknown', txRisk: 'uncertain' });
    expect(txClaim(controller.snapshot())).toBe('owed');

    receive({ observedPtt: 'unknown', releaseRequired: false, txReadback: 'unsupported' });
    tick(1);
    expect(controller.snapshot()).toMatchObject({ fresh: true, phase: 'idle', radioTx: 'unknown', txRisk: 'none' });
    expect(txClaim(controller.snapshot())).toBe('none');
  });

  // MOR-5457 (review): the retained claim is claim-only — a stale latched
  // intent must not survive into gesture routing, and a fresh document
  // that has not yet observed RX must not clear the warning.
  it('keeps a latched claim claim-only through the gap and until positive RX evidence', () => {
    const { controller } = start();
    receive({ intent: { kind: 'transmit' }, observedPtt: 'on', releaseRequired: true });
    tick(1);
    expect(controller.snapshot()).toMatchObject({ fresh: true, intent: 'latched', radioTx: 'on' });

    controller.invalidate();
    expect(controller.snapshot()).toMatchObject({
      fresh: false, intent: null, radioTx: 'unknown', txRisk: 'uncertain',
    });
    expect(txClaim(controller.snapshot())).toBe('owed');

    // New generation, first observation still pending: warning stays,
    // with the fresh document's own idle phase and no intent.
    receive({ observedPtt: 'unknown', releaseRequired: false });
    tick(1);
    expect(controller.snapshot()).toMatchObject({
      fresh: true, intent: null, phase: 'idle', radioTx: 'unknown', txRisk: 'uncertain',
    });
    expect(txClaim(controller.snapshot())).toBe('owed');

    receive({ observedPtt: 'off', releaseRequired: false });
    tick(1);
    expect(txClaim(controller.snapshot())).toBe('none');
  });

  it('clearClaim drops the retained claim until a fresh document arrives', () => {
    const { controller } = start();
    receive({ observedPtt: 'on', releaseRequired: true });
    tick(1);
    controller.invalidate();
    expect(txClaim(controller.snapshot())).toBe('owed');

    controller.clearClaim();
    expect(controller.snapshot()).toMatchObject({ fresh: false, radioTx: 'unknown', txRisk: 'none' });
    expect(txClaim(controller.snapshot())).toBe('none');

    receive({ observedPtt: 'off', releaseRequired: false });
    tick(1);
    expect(controller.snapshot()).toMatchObject({ fresh: true, radioTx: 'off' });
    expect(txClaim(controller.snapshot())).toBe('none');
  });

  it('a countdown the server clears publishes once more, then ticks stop', () => {
    const { seen } = start();
    receive({ ...PTT_ON, remainingMs: 5000 });
    tick(2);
    receive({ lastOperation: 'ptt_on' });

    tick(20);

    expect(seen.map((state) => [state.radioTx, state.remainingMs]))
      .toEqual([['on', 4750], ['on', 4500], ['off', null]]);
  });

  describe('authority event document (MOR-6705)', () => {
    let fetchMock!: ReturnType<typeof vi.fn>;
    let pendingFetches!: Array<(response: unknown) => void>;
    const emitAuthority = (data?: unknown) => {
      for (const handler of [...wsHarness.messages]) {
        handler({ type: 'event', name: 'managed_transmit_changed', data });
      }
    };

    beforeEach(() => {
      wsHarness.messages.clear();
      wsHarness.sessionState = 'connected';
      wsHarness.commands.length = 0;
      wsHarness.delivery.clear();
      pendingFetches = [];
      fetchMock = vi.fn(() => new Promise((resolve) => { pendingFetches.push(resolve); }));
      vi.stubGlobal('fetch', fetchMock);
    });
    afterEach(() => {
      vi.unstubAllGlobals();
    });

    it('applies a keyed event document at once while the refetch is still pending', async () => {
      const { controller, seen } = start();
      // A fresh receive picture: the event gate needs the store fresh.
      receive({});
      const keyed = validateManagedTransmitDocument(document(PTT_ON));
      const before = managedTransmitSnapshot();

      emitAuthority(keyed);

      expect(managedTransmitSnapshot()).not.toBe(before);
      expect(managedTransmitSnapshot()?.txObservation.observedPtt).toBe('on');
      expect(controller.snapshot()).toMatchObject({ fresh: true, intent: 'momentary', radioTx: 'on' });
      expect(seen[seen.length - 1]).toMatchObject({ intent: 'momentary', radioTx: 'on' });
      expect(fetchMock.mock.calls.length).toBe(1);

      pendingFetches.shift()?.({ ok: true, status: 200, json: async () => keyed });
      await vi.waitFor(() => {
        expect(controller.snapshot()).toMatchObject({ fresh: true, intent: 'momentary', radioTx: 'on' });
      });
      expect(fetchMock.mock.calls.length).toBe(1);
    });

    it('a newer receive event over a keyed picture applies nothing while the refetch still runs', () => {
      const { controller, seen } = start();
      receive({});
      emitAuthority(validateManagedTransmitDocument(document(PTT_ON)));
      expect(controller.snapshot()).toMatchObject({ fresh: true, intent: 'momentary', radioTx: 'on' });
      const shown = managedTransmitSnapshot();
      const revision = managedTransmitAppliedRevision();
      const published = controller.snapshot();
      const seenCount = seen.length;
      const calls = fetchMock.mock.calls.length;
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      try {
        // Built after the keyed document above: only the receive rule keeps it out.
        emitAuthority(validateManagedTransmitDocument(document({ observedPtt: 'off' })));

        expect(managedTransmitSnapshot()).toBe(shown);
        expect(managedTransmitAppliedRevision()).toBe(revision);
        expect(controller.snapshot()).toBe(published);
        expect(seen).toHaveLength(seenCount);
        // Skipped silently, but the refetch still runs.
        expect(warn).not.toHaveBeenCalled();
        expect(fetchMock.mock.calls.length).toBe(calls + 1);
      } finally {
        warn.mockRestore();
      }
    });

    // MOR-6705: a queued event can be older than this page's own key or
    // stop, so a releasing document from an event must never move the page
    // — only the refetch it triggers may. Both releasing shapes stay out:
    // intent rx with the release still owed, with PTT observed off or on.
    it.each<[string, { observedPtt: 'on' | 'off'; releaseRequired: boolean }]>([
      ['release owed', { observedPtt: 'off', releaseRequired: true }],
      ['release owed, PTT observed on', { observedPtt: 'on', releaseRequired: true }],
    ])('a releasing event document (%s) over a keyed picture applies nothing while the refetch still runs', (_label, input) => {
      const { controller, seen } = start();
      receive({});
      emitAuthority(validateManagedTransmitDocument(document(PTT_ON)));
      expect(controller.snapshot()).toMatchObject({ fresh: true, intent: 'momentary', radioTx: 'on' });
      const shown = managedTransmitSnapshot();
      const revision = managedTransmitAppliedRevision();
      const published = controller.snapshot();
      const seenCount = seen.length;
      const calls = fetchMock.mock.calls.length;
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      try {
        // Built after the keyed document above: only the releasing rule keeps it out.
        emitAuthority(validateManagedTransmitDocument(document(input)));

        expect(managedTransmitSnapshot()).toBe(shown);
        expect(managedTransmitAppliedRevision()).toBe(revision);
        expect(controller.snapshot()).toBe(published);
        expect(seen).toHaveLength(seenCount);
        // Skipped silently, but the refetch still runs.
        expect(warn).not.toHaveBeenCalled();
        expect(fetchMock.mock.calls.length).toBe(calls + 1);
      } finally {
        warn.mockRestore();
      }
    });

    it('a keyed event while the store is stale applies nothing', () => {
      const { controller } = start();
      const stateBefore = controller.snapshot();
      const before = managedTransmitSnapshot();
      const revision = managedTransmitAppliedRevision();
      const calls = fetchMock.mock.calls.length;
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      try {
        // Built last so only the staleness rule keeps it out.
        emitAuthority(validateManagedTransmitDocument(document(PTT_ON)));

        expect(managedTransmitSnapshot()).toBe(before);
        expect(managedTransmitAppliedRevision()).toBe(revision);
        expect(controller.snapshot()).toBe(stateBefore);
        // Skipped silently, but the refetch still runs.
        expect(warn).not.toHaveBeenCalled();
        expect(fetchMock.mock.calls.length).toBe(calls + 1);
      } finally {
        warn.mockRestore();
      }
    });

    // MOR-6705 review: a queued event can be older than this page's own key
    // or stop, so a receive document from an event must never move the page
    // off its key. Hold PTT, have ptt_on accepted, then let a receive event
    // sampled after the shown key arrive before the accept's refetch
    // answers: the page keeps its key, and releasing still sends ptt_off.
    it('a receive event between accept and refetch never ends the hold: release still sends ptt_off', async () => {
      const { controller } = start();
      setRadioReady(true);
      try {
        // The page already shows its key when the hold starts.
        receive(PTT_ON);

        controller.pttOn();
        await vi.waitFor(() => {
          expect(wsHarness.commands.some((command) => command.operation === 'ptt_on')).toBe(true);
        });
        const keyed = wsHarness.commands.filter((command) => command.operation === 'ptt_on');
        expect(keyed).not.toHaveLength(0);
        for (const command of keyed) {
          for (const deliver of [...wsHarness.delivery]) {
            deliver({ commandId: command.commandId, kind: 'response-ok' });
          }
        }
        // The accept's own read and the delivery wrapper's read are on the wire.
        await vi.waitFor(() => {
          expect(fetchMock.mock.calls.length).toBe(2);
        });

        // The accept's read, sampled before the event below.
        const keyedAnswer = validateManagedTransmitDocument(document(PTT_ON));
        // Sampled after the shown key: only the receive rule keeps it out.
        const receiveEvent = validateManagedTransmitDocument(document({ observedPtt: 'off' }));
        emitAuthority(receiveEvent);

        for (const resolve of pendingFetches.splice(0)) {
          resolve({ ok: true, status: 200, json: async () => keyedAnswer });
        }
        // Let every pending refetch settle before the release.
        for (let round = 0; round < 3; round += 1) {
          await new Promise((resolve) => setTimeout(resolve, 0));
        }

        const release = controller.pttOff();
        await vi.waitFor(
          () => {
            expect(wsHarness.commands.some((command) => command.operation === 'ptt_off')).toBe(true);
          },
          { timeout: 500 },
        );
        const stopped = wsHarness.commands.filter((command) => command.operation === 'ptt_off');
        expect(stopped).not.toHaveLength(0);
        for (const command of stopped) {
          for (const deliver of [...wsHarness.delivery]) {
            deliver({ commandId: command.commandId, kind: 'response-ok' });
          }
        }
        await release;
      } finally {
        setRadioReady(false);
      }
    });

    it('an invalid or missing event document applies nothing and still refetches', () => {
      const { controller } = start();
      const stateBefore = controller.snapshot();
      const before = managedTransmitSnapshot();
      const revision = managedTransmitAppliedRevision();
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      try {
        emitAuthority({ schemaVersion: 1, sampledAt: 'not-a-date', managedTransmit: null, txObservation: null });
        emitAuthority();

        expect(managedTransmitSnapshot()).toBe(before);
        expect(managedTransmitAppliedRevision()).toBe(revision);
        expect(controller.snapshot()).toBe(stateBefore);
        expect(fetchMock.mock.calls.length).toBe(2);
        expect(warn).toHaveBeenCalledTimes(2);
        for (const call of warn.mock.calls) {
          expect(String(call[0])).not.toContain('not-a-date');
          expect(String(call[0])).not.toContain('managedTransmit');
        }
      } finally {
        warn.mockRestore();
      }
    });

    it('ignores the event while the control session is not connected', () => {
      const { controller } = start();
      receive({});
      emitAuthority(validateManagedTransmitDocument(document(PTT_ON)));
      expect(controller.snapshot()).toMatchObject({ intent: 'momentary', radioTx: 'on' });
      const shown = managedTransmitSnapshot();
      const calls = fetchMock.mock.calls.length;

      wsHarness.sessionState = 'disconnected';
      // A newer keyed document would apply if the session were connected.
      emitAuthority(validateManagedTransmitDocument(document({
        ...PTT_ON, intent: { kind: 'transmit' }, lastOperation: 'transmit_on',
      })));

      expect(managedTransmitSnapshot()).toBe(shown);
      expect(controller.snapshot()).toMatchObject({ intent: 'momentary', radioTx: 'on' });
      expect(fetchMock.mock.calls.length).toBe(calls);
    });
  });
});

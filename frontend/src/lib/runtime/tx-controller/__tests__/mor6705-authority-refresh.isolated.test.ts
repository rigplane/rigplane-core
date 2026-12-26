import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ManagedTransmitDocument, ManagedTransmitIntent } from '$lib/types/managed-transmit';
import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';

vi.mock('$lib/runtime/adapters/tx-adapter', () => ({
  getTxAudioControl: () => ({
    onTxAudioDied: () => () => {},
    startManagedTx: async () => null,
    stopLocalAudio: () => {},
  }),
}));

const BASE = '/api/v1/managed-transmit';
const document = (second: number, {
  intent = { kind: 'rx' }, observedPtt = 'off', configuredSeconds = 180,
}: {
  intent?: ManagedTransmitIntent;
  observedPtt?: ManagedTransmitDocument['txObservation']['observedPtt'];
  configuredSeconds?: number;
} = {}): ManagedTransmitDocument => ({
  schemaVersion: 1,
  sampledAt: new Date(Date.UTC(2026, 11, 26, 0, 0, second)).toISOString(),
  managedTransmit: {
    status: 'available', intent, releaseRequired: intent.kind !== 'rx',
    txReadback: 'supported', lastError: null, notice: null, lastActuation: null, abortErrors: [],
    tot: { configuredSeconds, active: false, remainingMs: null, expiresAt: null },
  },
  txObservation: { observedPtt },
});
const settle = () => vi.advanceTimersByTimeAsync(1);

type Respond = (value: ManagedTransmitDocument) => void;
let cleanup: (() => void) | undefined;

async function setup() {
  const reads: Respond[] = [];
  const totWrites: Respond[] = [];
  vi.stubGlobal('fetch', (path: string, init?: RequestInit) => {
    const requests = path === BASE && !init?.method ? reads
      : path === `${BASE}/tot` && init?.method === 'PUT' ? totWrites : null;
    if (requests === null) throw new Error(`Unexpected request: ${path}`);
    return new Promise<Response>((resolve) => {
      requests.push((value) => resolve(new Response(JSON.stringify(value))));
    });
  });
  const ws = await import('$lib/transport/ws-client');
  const store = await import('$lib/stores/managed-transmit.svelte');
  const { setRadioReady } = await import('$lib/stores/connection.svelte');
  const { createManagedBrowserDependencies } = await import('../browser-dependencies');
  const { ManagedTxController } = await import('../managed-controller');

  store.receiveManagedTransmitSnapshot(document(0));
  const browser = createManagedBrowserDependencies();
  const tx = new ManagedTxController(browser.dependencies);
  cleanup = () => { tx.dispose(); browser.dispose(); ws.disconnectAll(); };

  ws.connect('ws://test/api/v1/ws');
  instances[0].simulateOpen();
  setRadioReady(true);
  const socket = instances[0];
  const signal = (data: ManagedTransmitDocument) => {
    socket.simulateMessage(JSON.stringify({ type: 'event', name: 'managed_transmit_changed', data }));
  };
  const commands = () => socket.sent
    .map((raw): { type: string; name: string; id: string } => JSON.parse(raw))
    .filter((frame) => frame.type === 'cmd');
  const accept = (name: string) => {
    const command = commands().find((frame) => frame.name === name);
    if (!command) throw new Error(`Missing ${name} command`);
    socket.simulateMessage(JSON.stringify({ type: 'response', id: command.id, ok: true }));
  };
  return { browser, store, tx, reads, totWrites, signal, commands, accept, disconnect: ws.disconnect };
}

describe('managed transmit authority reads (MOR-6705)', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', MockWebSocket);
    instances.length = 0;
  });

  afterEach(() => {
    cleanup?.();
    cleanup = undefined;
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('coalesces several events during a pending read into one follow-up', async () => {
    const { store, reads, signal } = await setup();
    const pending = store.refreshManagedTransmit();

    for (let i = 0; i < 3; i += 1) signal(document(1));
    expect(reads).toHaveLength(1);

    reads[0](document(2, { observedPtt: 'on' }));
    await pending;
    await settle();
    expect(store.managedTransmitSnapshot()).toEqual(document(2, { observedPtt: 'on' }));
    expect(reads).toHaveLength(2);

    reads[1](document(3));
    await settle();
    expect(reads).toHaveLength(2);
  });

  it('reads immediately when idle and leaves the store alone until the GET answers', async () => {
    const { store, tx, reads, signal } = await setup();
    const before = store.managedTransmitSnapshot();

    signal(document(1, { intent: { kind: 'transmit' }, observedPtt: 'on' }));
    expect(reads).toHaveLength(1);
    expect(store.managedTransmitSnapshot()).toBe(before);
    expect(tx.snapshot().radioTx).toBe('off');

    reads[0](document(2, { intent: { kind: 'ptt', owner: 'page' }, observedPtt: 'on' }));
    await settle();
    expect(store.managedTransmitSnapshot()?.sampledAt).toBe(document(2).sampledAt);
    expect(tx.snapshot()).toMatchObject({ intent: 'momentary', radioTx: 'on' });
  });

  it.each([false, true])('waits for both reads before dequeuing an event (command finishes first: %s)', async (commandFirst) => {
    const { browser, store, reads, signal, accept } = await setup();
    signal(document(1));
    signal(document(1));
    expect(reads).toHaveLength(1);

    const command = browser.dependencies.sendPtt('ptt_off');
    accept('ptt_off');
    await expect(command).resolves.toBe('accepted');
    expect(reads).toHaveLength(2);

    const eventAnswer = document(2);
    const commandAnswer = document(3, { observedPtt: 'on' });
    if (commandFirst) reads[1](commandAnswer);
    else reads[0](eventAnswer);
    await settle();
    expect(reads).toHaveLength(2);

    if (commandFirst) reads[0](eventAnswer);
    else reads[1](commandAnswer);
    await settle();
    expect(store.managedTransmitSnapshot()).toEqual(commandAnswer);
    expect(reads).toHaveLength(3);

    reads[2](document(4));
    await settle();
    expect(reads).toHaveLength(3);
  });

  it.each(['browser dispose', 'controller dispose', 'disconnect'] as const)(
    'drops a queued event on %s', async (when) => {
      const { browser, store, tx, reads, signal, disconnect } = await setup();
      const pending = store.refreshManagedTransmit();
      signal(document(1));
      expect(reads).toHaveLength(1);

      if (when === 'browser dispose') browser.dispose();
      else if (when === 'controller dispose') tx.dispose();
      else disconnect();

      reads[0](document(2));
      await pending;
      await settle();
      signal(document(3));
      expect(reads).toHaveLength(1);
    },
  );

  it('still sends ptt_off after a late TOT response, a queued RX event, and a superseded post-ON read', async () => {
    const { store, tx, reads, totWrites, signal, commands, accept } = await setup();
    const totUpdate = tx.setTot(90);
    expect(tx.pttOn()).toBe(true);
    await settle();
    expect(commands().map(({ name }) => name)).toEqual(['ptt_on']);
    accept('ptt_on');
    await settle();
    expect(reads).toHaveLength(2); // Command response and post-ON controller refresh.

    const keyed = document(1, { intent: { kind: 'ptt', owner: 'page' }, observedPtt: 'on', configuredSeconds: 90 });
    totWrites[0](keyed);
    await totUpdate;
    expect(tx.snapshot()).toMatchObject({ intent: 'momentary', configuredSeconds: 90 });
    signal(document(2, { observedPtt: 'on' }));

    // Keep a newer GET pending to supersede the post-ON read on both revisions.
    const newerIndex = reads.length;
    const newerRead = store.refreshManagedTransmit();
    reads[0](document(3));
    reads[1](document(3));
    await settle();

    const release = tx.pttOff();
    expect(commands().map(({ name }) => name)).toEqual(['ptt_on', 'ptt_off']);
    const releaseRefresh = reads.length;
    accept('ptt_off');
    await release;

    reads[newerIndex](document(4));
    reads[releaseRefresh](document(4));
    await newerRead;
    await settle();
    reads[releaseRefresh + 1]?.(document(4));
    await settle();
  });
});

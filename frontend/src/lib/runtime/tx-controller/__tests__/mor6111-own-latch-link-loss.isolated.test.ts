/**
 * MOR-6111 pass 9: interaction between MOR-6372 (own-latch stop on PTT) and
 * MOR-6111 (refuse local start while the radio link is not live).
 *
 * Real: the page host (`provideManagedAppTxHost`), the REAL
 * `ManagedTxController`, the REAL `submitManagedTransmit` store call and
 * the REAL `ManagedTransmitClient`. Faked: only `fetch`, the socket (the
 * shared `MockWebSocket` fake) and the microphone (`tx-adapter`).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createManagedTxGesture } from '../../../../components-v2/wiring/managed-tx-gesture';
import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';

const h = vi.hoisted(() => ({
  contexts: new Map<unknown, unknown>(),
  start: vi.fn(async (): Promise<string | null> => null),
  stop: vi.fn(),
  document: null as unknown,
  deferTransmitOn: false,
  releaseTransmitOn: null as null | (() => void),
}));
vi.mock('svelte', async (importOriginal) => {
  const actual = await importOriginal<typeof import('svelte')>();
  return {
    ...actual,
    getContext: (key: unknown) => h.contexts.get(key),
    setContext: (key: unknown, value: unknown) => { h.contexts.set(key, value); return value; },
  };
});
vi.mock('$lib/runtime/adapters/tx-adapter', () => ({
  getTxAudioControl: () => ({
    onTxAudioDied: () => () => {},
    startManagedTx: h.start,
    stopLocalAudio: h.stop,
  }),
}));

type WsClientModule = typeof import('$lib/transport/ws-client');
type ConnectionModule = typeof import('$lib/stores/connection.svelte');
type AppHostModule = typeof import('../managed-app-host');
type Message = { type?: unknown; level?: unknown; code?: unknown };
type SentOp = 'ptt_on' | 'ptt_off' | 'transmit_on' | 'force_off';

const rxDocument = () => ({
  schemaVersion: 1 as const,
  sampledAt: '2026-09-13T00:00:00.000Z',
  managedTransmit: {
    status: 'available' as const,
    intent: { kind: 'rx' as const },
    releaseRequired: false,
    lastError: null,
    lastActuation: null,
    abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
  },
  txObservation: { observedPtt: 'off' as const },
});
const pttDocument = () => ({
  ...rxDocument(),
  managedTransmit: {
    ...rxDocument().managedTransmit,
    intent: { kind: 'ptt' as const, owner: 'test' },
    releaseRequired: true,
  },
  txObservation: { observedPtt: 'on' as const },
});
const latchedDocument = () => ({
  ...rxDocument(),
  managedTransmit: {
    ...rxDocument().managedTransmit,
    intent: { kind: 'transmit' as const },
    releaseRequired: true,
  },
  txObservation: { observedPtt: 'on' as const },
});

const sentOps: SentOp[] = [];
const answered = new Set<string>();

class RecordingWebSocket extends MockWebSocket {
  override send(data: string) {
    super.send(data);
    try {
      const frame = JSON.parse(data) as { type?: unknown; name?: unknown };
      if (frame.type === 'cmd' && (frame.name === 'ptt_on' || frame.name === 'ptt_off')) {
        sentOps.push(frame.name);
        if (frame.name === 'ptt_off') h.document = rxDocument();
      }
    } catch {
      // ignore non-JSON frames
    }
  }
}

async function setup() {
  const wsClient = (await import('$lib/transport/ws-client')) as WsClientModule;
  const connection = (await import('$lib/stores/connection.svelte')) as ConnectionModule;
  const appHost = (await import('../managed-app-host')) as AppHostModule;
  const notes: Message[] = [];
  const offNotes = wsClient.onMessage((message) => {
    const note = message as Message;
    if (note.type === 'notification') notes.push(note);
  });
  const host = appHost.provideManagedAppTxHost({
    registerPreDisconnectBarrier: () => () => {},
    lifecycleReleaseSource: () => () => {},
  });
  const facade = appHost.getManagedAppTxController();
  connection.setRadioReady(true);
  wsClient.connect('ws://test/api/v1/ws');
  const socket = instances[instances.length - 1];
  socket.simulateOpen();
  host.refreshAuthority(3);
  await vi.waitFor(() => expect(facade.snapshot().fresh).toBe(true));
  notes.length = 0;
  return { wsClient, connection, host, facade, socket, notes, offNotes };
}

const settle = async () => {
  for (let i = 0; i < 25; i += 1) await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, 0));
};

const frames = (socket: MockWebSocket) => socket.sent.map((raw) => JSON.parse(raw) as { name?: unknown; id?: unknown });

/** Answer the oldest unanswered `name` command frame with a terminal response. */
const replyOk = (socket: MockWebSocket, name: string) => {
  const frame = frames(socket).find((item) => item.name === name && typeof item.id === 'string' && !answered.has(item.id));
  if (!frame) throw new Error(`no unanswered ${name} frame to answer`);
  answered.add(frame.id as string);
  if (name === 'ptt_on') h.document = pttDocument();
  if (name === 'ptt_off') h.document = rxDocument();
  socket.simulateMessage(JSON.stringify({ type: 'response', id: frame.id, ok: true }));
};

const deferTransmitOn = () => {
  h.deferTransmitOn = true;
  h.releaseTransmitOn = null;
};
const openTransmitOn = () => {
  h.deferTransmitOn = false;
  const release = h.releaseTransmitOn;
  h.releaseTransmitOn = null;
  release?.();
};

describe('MOR-6111 pass 9: own latch and link loss in ManagedTxController', () => {
  let originalWebSocket: typeof WebSocket;

  beforeEach(() => {
    instances.length = 0;
    answered.clear();
    sentOps.length = 0;
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the mock as the global WebSocket constructor
    globalThis.WebSocket = RecordingWebSocket;
    vi.resetModules();
    h.contexts.clear();
    h.document = rxDocument();
    h.deferTransmitOn = false;
    h.releaseTransmitOn = null;
    h.start.mockReset().mockResolvedValue(null);
    h.stop.mockClear();
    let latchCancelled = false;
    vi.stubGlobal('fetch', vi.fn(async (input: unknown, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/v1/managed-transmit/command'
        && (init?.method ?? 'GET').toUpperCase() === 'POST') {
        const body = JSON.parse(String(init?.body)) as { operation: 'transmit_on' | 'force_off' };
        sentOps.push(body.operation);
        if (body.operation === 'force_off') {
          latchCancelled = true;
          h.document = rxDocument();
        }
        if (body.operation === 'transmit_on') {
          latchCancelled = false;
          if (h.deferTransmitOn) {
            await new Promise<void>((resolve) => { h.releaseTransmitOn = resolve; });
          }
          if (!latchCancelled) h.document = latchedDocument();
        }
        return new Response(JSON.stringify({}), { status: 202 });
      }
      if (url === '/api/v1/managed-transmit') {
        return new Response(JSON.stringify(h.document), { status: 200 });
      }
      return new Response('not found', { status: 404 });
    }));
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    vi.unstubAllGlobals();
    vi.resetModules();
  });

  it('1. double tap with transmit_on held back, link drops, second press stops; the late accept gets one more silent force_off, link return does not rekey', async () => {
    const { wsClient, connection, host, facade, socket, notes, offNotes } = await setup();
    facade.pttOn();
    await vi.waitFor(() => expect(sentOps).toEqual(['ptt_on']));
    replyOk(socket, 'ptt_on');
    await settle();

    deferTransmitOn();
    facade.transmitOn();
    await vi.waitFor(() => expect(sentOps).toEqual(['ptt_on', 'ptt_off']));
    replyOk(socket, 'ptt_off');
    await vi.waitFor(() => {
      expect(sentOps).toEqual(['ptt_on', 'ptt_off', 'transmit_on']);
      expect(h.releaseTransmitOn).not.toBeNull();
    });

    connection.setRadioReady(false);
    facade.pttOn();
    await vi.waitFor(() => expect(sentOps).toEqual(['ptt_on', 'ptt_off', 'transmit_on', 'force_off']));
    await settle();
    expect(sentOps).toEqual(['ptt_on', 'ptt_off', 'transmit_on', 'force_off']);

    openTransmitOn();
    await settle();
    connection.setRadioReady(true);
    await settle();

    expect(sentOps).toEqual(['ptt_on', 'ptt_off', 'transmit_on', 'force_off', 'force_off']);
    expect(facade.snapshot()).toMatchObject({ phase: 'idle', intent: null });
    expect(notes).toEqual([]);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('2. own latch on, link not live, one tap sends force_off unconditionally with no authority-unavailable notice', async () => {
    const { wsClient, connection, host, facade, notes, offNotes } = await setup();
    h.document = latchedDocument();
    facade.transmitOn();
    await vi.waitFor(() => expect(sentOps).toEqual(['transmit_on']));
    await settle();

    connection.setRadioReady(false);
    h.document = rxDocument();
    facade.pttOn();
    await vi.waitFor(() => expect(sentOps).toEqual(['transmit_on', 'force_off']));
    await settle();
    await facade.pttOff();
    await settle();

    expect(sentOps).toEqual(['transmit_on', 'force_off']);
    expect(notes).toEqual([]);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('3. link not live, no own latch, latch started elsewhere is on: tap is refused with one notice and sends nothing', async () => {
    const { wsClient, connection, host, facade, notes, offNotes } = await setup();
    h.document = latchedDocument();
    host.refreshAuthority(4);
    await vi.waitFor(() => expect(facade.snapshot()).toMatchObject({ fresh: true, intent: 'latched' }));
    notes.length = 0;

    connection.setRadioReady(false);
    facade.pttOn();
    await settle();
    await facade.pttOff();
    await settle();

    expect(sentOps).toEqual([]);
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('4. link not live after first tap sent ptt_on: refused second tap sends ptt_off once and no force_off', async () => {
    const { wsClient, connection, host, facade, socket, notes, offNotes } = await setup();
    facade.pttOn();
    await vi.waitFor(() => expect(sentOps).toEqual(['ptt_on']));
    replyOk(socket, 'ptt_on');
    await settle();

    connection.setRadioReady(false);
    facade.transmitOn();
    await vi.waitFor(() => expect(sentOps).toEqual(['ptt_on', 'ptt_off']));
    replyOk(socket, 'ptt_off');
    await settle();

    expect(sentOps).toEqual(['ptt_on', 'ptt_off']);
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);
    await vi.waitFor(() => expect(facade.snapshot()).toMatchObject({ phase: 'idle' }));
    expect(sentOps).toEqual(['ptt_on', 'ptt_off']);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('5. after row 2 the link returns: no transmit_on or ptt_on is sent by itself', async () => {
    const { wsClient, connection, host, facade, notes, offNotes } = await setup();
    h.document = latchedDocument();
    facade.transmitOn();
    await vi.waitFor(() => expect(sentOps).toEqual(['transmit_on']));
    await settle();

    connection.setRadioReady(false);
    h.document = rxDocument();
    facade.pttOn();
    await vi.waitFor(() => expect(sentOps).toEqual(['transmit_on', 'force_off']));
    await settle();
    await facade.pttOff();
    await settle();

    connection.setRadioReady(true);
    await settle();

    expect(sentOps).toEqual(['transmit_on', 'force_off']);
    expect(notes).toEqual([]);
    expect(facade.snapshot()).toMatchObject({ phase: 'idle', intent: null });

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('6. refused first tap on link loss does not open double-tap window when link returns within 300 ms', async () => {
    const { wsClient, connection, host, facade, socket, notes, offNotes } = await setup();
    const release: { run: (() => void) | null } = { run: null };
    const gesture = createManagedTxGesture(
      {
        latched: () => { const s = facade.snapshot(); return s.fresh && s.intent === 'latched'; },
        transmitAvailable: () => facade.snapshot().fresh,
      },
      facade,
      {
        schedule: (cb) => { release.run = cb; return cb; },
        cancel: () => { release.run = null; },
      },
    );

    connection.setRadioReady(false);
    gesture.down();
    gesture.up();
    await settle();
    expect(sentOps).toEqual([]);
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);

    connection.setRadioReady(true);
    await vi.waitFor(() => expect(facade.snapshot().fresh).toBe(true));
    gesture.down();
    await vi.waitFor(() => expect(sentOps).toEqual(['ptt_on']));
    replyOk(socket, 'ptt_on');
    gesture.up();
    expect(release.run).not.toBeNull();
    release.run?.();
    await vi.waitFor(() => expect(sentOps).toEqual(['ptt_on', 'ptt_off']));
    replyOk(socket, 'ptt_off');
    await settle();

    expect(sentOps).toEqual(['ptt_on', 'ptt_off']);

    gesture.destroy();
    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });
});

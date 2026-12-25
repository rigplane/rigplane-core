/**
 * MOR-6111: a press that is still waiting for the microphone when the
 * provider generation changes belongs to the old provider and is dropped
 * before it can be sent on the new one — hold, hotkey, latch and double
 * tap alike. The microphone closes, the flow is idle, letting go later
 * sends nothing, and a new press works, with exactly one notice.
 *
 * Real: the page host (`provideManagedAppTxHost`), the REAL
 * `ManagedTxController`, the REAL `submitManagedTransmit` store call and
 * the REAL `ManagedTransmitClient`. Faked: only `fetch`, the socket (the
 * shared `MockWebSocket` fake) and the microphone (`tx-adapter`).
 * `vi.resetModules()` runs every `it()` because `ws-client` holds
 * module-level singletons.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';

const h = vi.hoisted(() => ({
  contexts: new Map<unknown, unknown>(),
  start: vi.fn(async (): Promise<string | null> => null),
  stop: vi.fn(),
  document: null as unknown,
  releaseMic: null as null | (() => void),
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
const latchedDocument = () => ({
  ...rxDocument(),
  managedTransmit: {
    ...rxDocument().managedTransmit,
    intent: { kind: 'transmit' as const },
    releaseRequired: true,
  },
  txObservation: { observedPtt: 'on' as const },
});

const posts: unknown[] = [];
const answered = new Set<string>();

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
const countFrames = (socket: MockWebSocket, name: string) =>
  frames(socket).filter((frame) => frame.name === name).length;

/** Answer the oldest unanswered `name` command frame with a terminal response. */
const replyOk = (socket: MockWebSocket, name: string) => {
  const frame = frames(socket).find((item) => item.name === name && typeof item.id === 'string' && !answered.has(item.id));
  if (!frame) throw new Error(`no unanswered ${name} frame to answer`);
  answered.add(frame.id as string);
  socket.simulateMessage(JSON.stringify({ type: 'response', id: frame.id, ok: true }));
};

const deferMic = () => {
  h.releaseMic = null;
  h.start.mockImplementation(() => new Promise<string | null>((resolve) => {
    h.releaseMic = () => resolve(null);
  }));
};
const openMic = () => {
  const release = h.releaseMic;
  h.releaseMic = null;
  release?.();
};

describe('MOR-6111 generation change drops a start still waiting for the microphone', () => {
  let originalWebSocket: typeof WebSocket;

  beforeEach(() => {
    instances.length = 0;
    answered.clear();
    posts.length = 0;
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the mock as the global WebSocket constructor
    globalThis.WebSocket = MockWebSocket;
    vi.resetModules();
    h.contexts.clear();
    h.document = rxDocument();
    h.releaseMic = null;
    h.start.mockReset().mockResolvedValue(null);
    h.stop.mockClear();
    vi.stubGlobal('fetch', vi.fn(async (input: unknown, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/v1/managed-transmit/command'
        && (init?.method ?? 'GET').toUpperCase() === 'POST') {
        posts.push(JSON.parse(String(init?.body)));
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

  it('drops a latch press: no POST, mic closed, idle, exactly one notice, then a new press works', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    deferMic();
    facade.transmitOn();
    await vi.waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));

    host.refreshAuthority(4);
    openMic();
    await settle();

    expect(posts).toEqual([]);
    expect(h.stop).toHaveBeenCalledTimes(1);
    expect(facade.snapshot()).toMatchObject({ phase: 'idle' });
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);

    // Letting go later sends nothing wrong.
    await facade.pttOff();
    await settle();
    expect(countFrames(socket, 'ptt_off')).toBe(0);
    expect(posts).toEqual([]);

    // A new press works and posts the transmit request.
    h.start.mockResolvedValue(null);
    h.document = latchedDocument();
    facade.transmitOn();
    await vi.waitFor(() => expect(posts).toEqual([{ operation: 'transmit_on' }]));
    await settle();
    expect(notes).toHaveLength(1);
    expect(h.stop).toHaveBeenCalledTimes(1);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('drops a hold press: no ptt_on frame, mic closed, idle, exactly one notice, then a new press works', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    deferMic();
    facade.pttOn();
    await vi.waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));

    host.refreshAuthority(4);
    openMic();
    await settle();

    expect(countFrames(socket, 'ptt_on')).toBe(0);
    expect(posts).toEqual([]);
    expect(h.stop).toHaveBeenCalledTimes(1);
    expect(facade.snapshot()).toMatchObject({ phase: 'idle' });
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);

    // Letting go later sends nothing wrong.
    await facade.pttOff();
    await settle();
    expect(countFrames(socket, 'ptt_off')).toBe(0);
    expect(posts).toEqual([]);

    // A new hold presses the radio again.
    h.start.mockResolvedValue(null);
    facade.pttOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_on')).toBe(1));
    replyOk(socket, 'ptt_on');
    await facade.pttOff();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_off')).toBe(1));
    expect(notes).toHaveLength(1);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('drops a double tap: no ptt_on frame and no POST, exactly one notice, then a new double tap works', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    deferMic();
    facade.pttOn();
    await vi.waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));
    facade.transmitOn();

    host.refreshAuthority(4);
    openMic();
    await settle();

    expect(countFrames(socket, 'ptt_on')).toBe(0);
    expect(posts).toEqual([]);
    expect(h.stop).toHaveBeenCalledTimes(1);
    expect(facade.snapshot()).toMatchObject({ phase: 'idle' });
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);

    await facade.pttOff();
    await settle();
    expect(countFrames(socket, 'ptt_off')).toBe(0);
    expect(posts).toEqual([]);

    // A new double tap keys the radio and posts the transmit request.
    h.start.mockResolvedValue(null);
    h.document = latchedDocument();
    facade.pttOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_on')).toBe(1));
    replyOk(socket, 'ptt_on');
    facade.transmitOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_off')).toBe(1));
    replyOk(socket, 'ptt_off');
    await vi.waitFor(() => expect(posts).toEqual([{ operation: 'transmit_on' }]));
    expect(notes).toHaveLength(1);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('still reports once when the generation goes to null and then to the new value', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    deferMic();
    facade.transmitOn();
    await vi.waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));

    host.refreshAuthority(null);
    host.refreshAuthority(7);
    openMic();
    await settle();

    expect(posts).toEqual([]);
    expect(countFrames(socket, 'ptt_on')).toBe(0);
    expect(h.stop).toHaveBeenCalledTimes(1);
    expect(facade.snapshot()).toMatchObject({ phase: 'idle' });
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('sends the request when the microphone is slow but the generation never changes', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    h.document = latchedDocument();
    deferMic();
    facade.transmitOn();
    await vi.waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));

    openMic();
    await vi.waitFor(() => expect(posts).toEqual([{ operation: 'transmit_on' }]));
    await settle();

    expect(notes).toEqual([]);
    expect(h.stop).not.toHaveBeenCalled();
    expect(countFrames(socket, 'ptt_on')).toBe(0);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('stays silent when the generation changes with nothing waiting', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();

    host.refreshAuthority(4);
    await settle();

    expect(notes).toEqual([]);
    expect(posts).toEqual([]);
    expect(countFrames(socket, 'ptt_on')).toBe(0);
    expect(h.stop).not.toHaveBeenCalled();
    expect(facade.snapshot()).toMatchObject({ phase: 'idle', fresh: true });

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('leaves a transmission that is on alone: no notice, nothing sent, mic stays open', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    h.document = latchedDocument();
    facade.transmitOn();
    await vi.waitFor(() => expect(posts).toEqual([{ operation: 'transmit_on' }]));
    await vi.waitFor(() => expect(facade.snapshot().intent).toBe('latched'));
    expect(notes).toEqual([]);
    const stops = h.stop.mock.calls.length;

    host.refreshAuthority(4);
    await settle();

    expect(notes).toEqual([]);
    expect(posts).toEqual([{ operation: 'transmit_on' }]);
    expect(countFrames(socket, 'ptt_on')).toBe(0);
    expect(h.stop.mock.calls.length).toBe(stops);
    expect(facade.snapshot()).toMatchObject({ intent: 'latched' });

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });
});

/**
 * MOR-6111 follow-up: three small corrections to the page rule.
 *
 * 1. A press while the page already knows the link is down is refused at
 *    once (hold and latch): no microphone, nothing sent, flow idle, exactly
 *    one notice; a later release sends nothing and the next press works.
 * 2. Double tap: the latch part is still unsent although `ptt_on` was sent —
 *    a generation change while the second-tap `ptt_off` is unanswered drops
 *    the latch (no POST, one notice, mic closed) while the `ptt_off` already
 *    on the wire stays sent.
 * 3. A start whose microphone was already refused is not reported again on
 *    a later generation change (hold and latch).
 *
 * Real: the page host (`provideManagedAppTxHost`), the REAL
 * `ManagedTxController`, the REAL `submitManagedTransmit` store call and
 * the REAL `ManagedTransmitClient`. Faked: only `fetch`, the socket (the
 * shared `MockWebSocket` fake) and the microphone (`tx-adapter`).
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

/** The station's answer to a `ptt_off` whose release it already owes to this
 *  owner (tests/test_web_managed_ptt_rejection.py pins the station's side). */
const LATE_RELEASE_ANSWER = { ok: true, result: {} };

const posts: unknown[] = [];
const answered = new Set<string>();

class StationWebSocket extends MockWebSocket {
  override send(data: string) {
    super.send(data);
    try {
      const frame = JSON.parse(data) as { type?: unknown; name?: unknown };
      if (frame.type === 'cmd' && frame.name === 'ptt_off') {
        h.document = rxDocument();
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
const countFrames = (socket: MockWebSocket, name: string) =>
  frames(socket).filter((frame) => frame.name === name).length;

/** Answer the oldest unanswered `name` command frame with a terminal response. */
const replyOk = (socket: MockWebSocket, name: string) => {
  const frame = frames(socket).find((item) => item.name === name && typeof item.id === 'string' && !answered.has(item.id));
  if (!frame) throw new Error(`no unanswered ${name} frame to answer`);
  answered.add(frame.id as string);
  if (name === 'ptt_on') h.document = pttDocument();
  if (name === 'ptt_off') h.document = rxDocument();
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

describe('MOR-6111 follow-up: press while the link is down, double-tap drop, mic-refused silence', () => {
  let originalWebSocket: typeof WebSocket;

  beforeEach(() => {
    instances.length = 0;
    answered.clear();
    posts.length = 0;
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the mock as the global WebSocket constructor
    globalThis.WebSocket = StationWebSocket;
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
        const body = JSON.parse(String(init?.body)) as { operation?: string };
        posts.push(body);
        if (body.operation === 'transmit_on') h.document = latchedDocument();
        if (body.operation === 'force_off') h.document = rxDocument();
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

  it('refuses a hold press while the link is down: mic never asked, nothing sent, one notice, release quiet, next press works', async () => {
    const { wsClient, connection, host, facade, socket, notes, offNotes } = await setup();
    deferMic();
    connection.setRadioReady(false);
    facade.pttOn();
    await settle();

    expect(h.start).not.toHaveBeenCalled();

    connection.setRadioReady(true);
    openMic();
    await settle();

    expect(countFrames(socket, 'ptt_on')).toBe(0);
    expect(posts).toEqual([]);
    expect(h.stop).not.toHaveBeenCalled();
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);

    await facade.pttOff();
    await settle();
    expect(countFrames(socket, 'ptt_off')).toBe(0);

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

  it('refuses a latch press while the link is down: mic never asked, no POST, one notice, next press works', async () => {
    const { wsClient, connection, host, facade, socket, notes, offNotes } = await setup();
    deferMic();
    connection.setRadioReady(false);
    facade.transmitOn();
    await settle();

    expect(h.start).not.toHaveBeenCalled();

    connection.setRadioReady(true);
    openMic();
    await settle();

    expect(posts).toEqual([]);
    expect(countFrames(socket, 'ptt_on')).toBe(0);
    expect(h.stop).not.toHaveBeenCalled();
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);

    await facade.pttOff();
    await settle();
    expect(countFrames(socket, 'ptt_off')).toBe(0);
    expect(posts).toEqual([]);

    h.start.mockResolvedValue(null);
    h.document = latchedDocument();
    facade.transmitOn();
    await vi.waitFor(() => expect(posts).toEqual([{ operation: 'transmit_on' }]));
    expect(notes).toHaveLength(1);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('shares one notice and its 3 s debounce with a refused command; every refusal is still logged', async () => {
    const { wsClient, connection, host, facade, notes, offNotes } = await setup();
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    connection.setRadioReady(false);
    facade.pttOn();
    facade.transmitOn();
    wsClient.sendCommand('set_freq', { freq: 14_074_000, receiver: 0 });

    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);
    expect(warn.mock.calls).toEqual(['ptt_on', 'transmit_on', 'set_freq'].map(
      (name) => ['[cmd] blocked while radio health is degraded', name],
    ));

    warn.mockRestore();
    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('drops the latch when the generation changes while the second-tap ptt_off is unanswered', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    facade.pttOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_on')).toBe(1));
    replyOk(socket, 'ptt_on');
    await settle();

    facade.transmitOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_off')).toBe(1));

    host.refreshAuthority(4);
    replyOk(socket, 'ptt_off');
    await settle();

    expect(posts).toEqual([]);
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);
    expect(h.stop).toHaveBeenCalledTimes(1);
    expect(facade.snapshot()).toMatchObject({ phase: 'idle' });

    h.document = latchedDocument();
    facade.transmitOn();
    await vi.waitFor(() => expect(posts).toEqual([{ operation: 'transmit_on' }]));
    expect(notes).toHaveLength(1);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('does not report a refused hold again when the generation changes', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    h.start.mockResolvedValue('denied');
    facade.pttOn();
    await vi.waitFor(() => expect(h.stop).toHaveBeenCalledTimes(1));
    await settle();

    expect(countFrames(socket, 'ptt_on')).toBe(0);
    expect(notes).toEqual([]);

    host.refreshAuthority(4);
    await settle();

    expect(notes).toEqual([]);
    expect(posts).toEqual([]);
    expect(countFrames(socket, 'ptt_on')).toBe(0);
    expect(h.stop).toHaveBeenCalledTimes(1);

    h.start.mockResolvedValue(null);
    facade.pttOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_on')).toBe(1));
    replyOk(socket, 'ptt_on');
    await facade.pttOff();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_off')).toBe(1));
    expect(notes).toEqual([]);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('releases a sent hold when the second tap is refused with the link down: one ptt_off, no latch, one notice, next press works', async () => {
    const { wsClient, connection, host, facade, socket, notes, offNotes } = await setup();
    facade.pttOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_on')).toBe(1));
    replyOk(socket, 'ptt_on');
    await settle();
    expect(h.stop).not.toHaveBeenCalled();

    connection.setRadioReady(false);
    facade.transmitOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_off')).toBe(1));
    replyOk(socket, 'ptt_off');
    await settle();

    expect(posts).toEqual([]);
    expect(notes.map((note) => [note.level, note.code])).toEqual([['warning', 'commandRefusedLinkDegraded']]);
    expect(h.stop).toHaveBeenCalledTimes(1);
    await vi.waitFor(() => expect(facade.snapshot()).toMatchObject({ phase: 'idle' }));
    expect(posts).toEqual([]);
    expect(countFrames(socket, 'ptt_off')).toBe(1);

    connection.setRadioReady(true);
    facade.pttOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_on')).toBe(2));
    replyOk(socket, 'ptt_on');
    await facade.pttOff();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_off')).toBe(2));
    expect(notes).toHaveLength(1);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('releases a sent hold when the second tap is refused on a stale snapshot: one ptt_off, no latch, one notice, next press works', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    facade.pttOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_on')).toBe(1));
    replyOk(socket, 'ptt_on');
    await settle();
    expect(h.stop).not.toHaveBeenCalled();

    // Host path that invalidates: a provider change drops the cached
    // document, so the snapshot the second tap reads is not fresh.
    host.refreshAuthority(4);
    facade.transmitOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_off')).toBe(1));
    replyOk(socket, 'ptt_off');
    await settle();

    expect(posts).toEqual([]);
    expect(notes.map((note) => [note.level, note.code])).toEqual([['error', 'txAuthorityUnavailable']]);
    expect(h.stop).toHaveBeenCalledTimes(1);
    expect(facade.snapshot()).toMatchObject({ phase: 'idle' });

    await vi.waitFor(() => expect(facade.snapshot().fresh).toBe(true));
    facade.pttOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_on')).toBe(2));
    replyOk(socket, 'ptt_on');
    await facade.pttOff();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_off')).toBe(2));
    expect(notes).toHaveLength(1);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('lets go quietly after the station ended the transmission of a lost radio (MOR-5777)', async () => {
    const { wsClient, connection, host, facade, socket, notes, offNotes } = await setup();
    facade.pttOn();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_on')).toBe(1));
    replyOk(socket, 'ptt_on');
    await settle();

    // The radio fell silent: the station ended the transmission and owes its
    // release. The user lets go before the page has read that.
    const owed = {
      ...rxDocument(), managedTransmit: { ...rxDocument().managedTransmit, releaseRequired: true },
      txObservation: { observedPtt: 'unknown' as const },
    };
    h.document = owed;
    connection.setRadioReady(false);

    facade.pttOff();
    await vi.waitFor(() => expect(countFrames(socket, 'ptt_off')).toBe(1));
    const frame = frames(socket).find((item) => item.name === 'ptt_off')!;
    h.document = owed;
    socket.simulateMessage(JSON.stringify({ type: 'response', id: frame.id, ...LATE_RELEASE_ANSWER }));
    await settle();

    expect(notes).toEqual([]);
    expect(facade.snapshot()).toMatchObject({ intent: null, releaseRequired: true });

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });

  it('does not report a refused latch again when the generation changes', async () => {
    const { wsClient, host, facade, socket, notes, offNotes } = await setup();
    h.start.mockResolvedValue('denied');
    facade.transmitOn();
    await vi.waitFor(() => expect(h.stop).toHaveBeenCalledTimes(1));
    await settle();

    expect(posts).toEqual([]);
    expect(notes).toEqual([]);

    host.refreshAuthority(4);
    await settle();

    expect(notes).toEqual([]);
    expect(posts).toEqual([]);
    expect(h.stop).toHaveBeenCalledTimes(1);

    h.start.mockResolvedValue(null);
    h.document = latchedDocument();
    facade.transmitOn();
    await vi.waitFor(() => expect(posts).toEqual([{ operation: 'transmit_on' }]));
    expect(notes).toEqual([]);

    host.dispose();
    offNotes();
    wsClient.disconnect();
    await settle();
  });
});

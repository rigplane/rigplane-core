import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ManagedTransmitDocument, ManagedTransmitIntent } from '$lib/types/managed-transmit';
import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';

// MOR-4646: the page loaded without a session and asks for it again while the
// operator works. Real host, TX controller, controller client, control channel
// and managed-transmit store; only the station's HTTP and socket answers, the
// microphone and the Svelte context are stood in for.
const h = vi.hoisted(() => ({
  contexts: new Map<unknown, unknown>(),
  startMic: vi.fn<() => Promise<string | null>>(),
}));
vi.mock('svelte', async (original) => ({
  ...await original<typeof import('svelte')>(),
  getContext: (key: unknown) => h.contexts.get(key),
  setContext: (key: unknown, value: unknown) => { h.contexts.set(key, value); return value; },
}));
vi.mock('$lib/runtime/adapters/tx-adapter', () => ({
  getTxAudioControl: () => ({
    onTxAudioDied: () => () => {}, startManagedTx: h.startMic, stopLocalAudio: () => {},
  }),
}));

const KEY = 'c'.repeat(64);
const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const grant = () => reply({ controller_key: KEY, generation, ttl_ms: 6000, heartbeat_ms: 2000 }, 201);
const controllerStatus = () => reply({ protocol_version: 1, mode, state: 'idle', generation });
const settle = () => vi.advanceTimersByTimeAsync(1);
const tick = () => vi.advanceTimersByTimeAsync(2000);

const hang = (signal?: AbortSignal | null) => new Promise<Response>((_resolve, reject) => {
  signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
});

type Air = { intent: ManagedTransmitIntent; observedPtt: 'on' | 'off'; releaseRequired?: boolean };
const RX: Air = { intent: { kind: 'rx' }, observedPtt: 'off' };
let air: Air;
let commands: string[];
let posts: number;
let deletes: string[];
/** The station's answers to the session requests after the failed one; then it grants. */
let answers: Array<(signal?: AbortSignal | null) => Promise<Response>>;
let statusAnswers: Array<() => Response | Promise<Response>>;
let mode: 'local' | 'remote' | 'hanging';
let generation: number;

function key(name: string): void {
  commands.push(name);
  if (name === 'ptt_on') air = { intent: { kind: 'ptt', owner: 'page' }, observedPtt: 'on' };
  else if (name === 'transmit_on') air = { intent: { kind: 'transmit' }, observedPtt: 'on' };
  else air = RX;
}

class StationSocket extends MockWebSocket {
  override answersPings = true;
  override send(data: string) {
    super.send(data);
    const { type, name, id } = JSON.parse(data) as { type: string; name?: string; id?: string };
    if (type !== 'cmd' || !name?.startsWith('ptt_')) return;
    key(name);
    queueMicrotask(() => this.simulateMessage(JSON.stringify({ type: 'response', id, ok: true })));
  }
}

const document = (): ManagedTransmitDocument => ({
  schemaVersion: 1, sampledAt: new Date().toISOString(),
  managedTransmit: {
    status: 'available', intent: air.intent, releaseRequired: air.releaseRequired ?? false,
    lastError: null, lastActuation: null, abortErrors: [],
    tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
  },
  txObservation: { observedPtt: air.observedPtt },
});

async function loadWithoutSession() {
  const { controllerClient } = await import('$lib/transport/controller-client');
  const transport = await import('$lib/transport/ws-client');
  const { setRadioReady } = await import('$lib/stores/connection.svelte');
  const { provideManagedAppTxHost, getManagedAppTxController } = await import('../managed-app-host');
  await controllerClient.prepare();
  expect(controllerClient.session).toBe(false);
  const host = provideManagedAppTxHost({
    registerPreDisconnectBarrier: () => () => {}, lifecycleReleaseSource: () => () => {},
  });
  transport.connect('wss://station.test/api/v1/ws');
  setRadioReady(true);
  const held = instances[0];
  held.simulateOpen();
  host.refreshAuthority(1);
  await settle();
  const tx = getManagedAppTxController();
  expect(tx.snapshot().fresh).toBe(true);
  const airChanged = async (next: Air) => {
    air = next;
    held.simulateMessage(JSON.stringify({ type: 'event', name: 'managed_transmit_changed', data: {} }));
    await settle();
  };
  /** The page still sits on the socket it was keyed through, without a session. */
  const expectUndisturbed = () => {
    expect(controllerClient.active).toBe(true);
    expect(controllerClient.remote).toBe(false);
    expect(controllerClient.session).toBe(false);
    expect(instances).toHaveLength(1);
    expect(held.readyState).toBe(MockWebSocket.OPEN);
  };
  const expectLateSession = () => {
    expect(controllerClient.session).toBe(true);
    expect(held.readyState).toBe(MockWebSocket.CLOSED);
    expect(instances).toHaveLength(2);
    expect(instances[1].protocol).toBe(`rigplane-controller-v1.${KEY}`);
  };
  return { controllerClient, host, tx, airChanged, expectUndisturbed, expectLateSession };
}

describe('a session that comes late never disturbs a transmission (MOR-4646)', () => {
  beforeEach(() => {
    vi.resetModules(); vi.useFakeTimers();
    instances.length = 0; h.contexts.clear(); h.startMic.mockReset().mockResolvedValue(null);
    air = RX; commands = []; posts = 0; deletes = []; answers = []; mode = 'local';
    statusAnswers = []; generation = 1;
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.stubGlobal('WebSocket', StationSocket);
    vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
      if (path === '/api/v1/controller') {
        if (init?.method === 'DELETE') {
          deletes.push(new Headers(init.headers).get('X-RigPlane-Controller') ?? '');
          return reply({});
        }
        if (init?.method === 'POST') {
          posts += 1;
          if (posts === 1) throw new TypeError('Failed to fetch');
          if (mode === 'remote') generation += 1; // an exclusive grant advances the generation
          return (answers.shift() ?? (async () => grant()))(init.signal);
        }
        const answer = statusAnswers.shift();
        if (answer) return answer();
        if (mode === 'hanging') return hang(init?.signal);
        return controllerStatus();
      }
      if (path === '/api/v1/managed-transmit') return reply(document());
      if (path === '/api/v1/managed-transmit/command') {
        key((JSON.parse(String(init?.body)) as { operation: string }).operation);
        return reply({}, 202);
      }
      return reply({});
    }));
  });
  afterEach(async () => {
    const { controllerClient } = await import('$lib/transport/controller-client');
    const { disconnectAll } = await import('$lib/transport/ws-client');
    disconnectAll(); await controllerClient.release();
    vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); vi.resetModules();
  });

  it('hands back a grant that lands on a press, and takes one after the release', async () => {
    const page = await loadWithoutSession();
    let land!: (response: Response) => void;
    const claimed = new Promise<Response>((resolve) => { land = resolve; });
    let asked = false;
    answers.push(() => { asked = true; return claimed; });
    await tick();
    expect(asked).toBe(true);
    const pressed = page.controllerClient.epoch;
    page.tx.pttOn();
    await settle();
    expect(commands).toEqual(['ptt_on']);
    land(grant());
    await settle();
    page.expectUndisturbed(); // `active` false drops the page's transmit audio
    expect(page.controllerClient.current(pressed)).toBe(true);
    expect(deletes).toEqual([KEY]);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(posts).toBe(2);
    page.tx.pttOff();
    await settle();
    expect(commands).toEqual(['ptt_on', 'ptt_off']);
    await tick();
    page.expectLateSession();
    page.host.dispose();
  });

  it('a request without an answer refuses neither the press nor its release, and is asked again', async () => {
    const page = await loadWithoutSession();
    mode = 'hanging';
    await tick();
    page.tx.pttOn();
    await settle();
    page.tx.pttOff();
    await settle();
    expect(commands).toEqual(['ptt_on', 'ptt_off']);
    page.expectUndisturbed();
    mode = 'local';
    answers.push(hang); // the claim itself hangs once as well
    await vi.advanceTimersByTimeAsync(18_000);
    expect(posts).toBe(3);
    page.expectLateSession();
    page.host.dispose();
  });

  it('asks nothing after a disconnect, and again once the page is connected', async () => {
    const page = await loadWithoutSession();
    const { systemController } = await import('$lib/runtime/system-controller');
    let land!: (response: Response) => void;
    answers.push(() => new Promise((resolve) => { land = resolve; }));
    await tick();
    expect(posts).toBe(2);
    await systemController.disconnect();
    land(grant()); // lands on a page that has left
    await vi.advanceTimersByTimeAsync(10_000);
    expect(posts).toBe(2);
    expect(page.controllerClient.session).toBe(false);
    expect(deletes).toEqual([KEY]);
    systemController.connect();
    instances[1].simulateOpen();
    await tick();
    expect(page.controllerClient.session).toBe(true);
    page.host.dispose();
  });

  it('gets its session while the radio is away, once the start it drops is gone', async () => {
    const page = await loadWithoutSession();
    const { setRadioReady } = await import('$lib/stores/connection.svelte');
    h.startMic.mockReturnValue(new Promise(() => {}));
    page.tx.transmitOn();
    await tick();
    expect(posts).toBe(1);
    // The radio is lost and retried on a control socket that stays open: the
    // waiting lock is dropped, and a new press is refused. (A waiting hold
    // would end by that refused press alone.)
    setRadioReady(false);
    page.host.refreshAuthority(2);
    expect(page.tx.pttOn()).toBe(false);
    page.expectUndisturbed();
    await tick();
    page.expectLateSession();
    expect(commands).toEqual([]);
    page.host.dispose();
  });

  it('a station switched to remote mode is not asked for its exclusive grant', async () => {
    const page = await loadWithoutSession();
    mode = 'remote';
    await vi.advanceTimersByTimeAsync(10_000);
    expect(posts).toBe(1);
    page.expectUndisturbed();
    page.host.dispose();
  });

  it('MOR-4646 a mode switched to remote between the read and the claim: the grant is handed back', async () => {
    const page = await loadWithoutSession();
    statusAnswers.push(() => {
      const local = controllerStatus();
      mode = 'remote';
      generation += 1;
      return local;
    });
    await tick();
    page.expectUndisturbed();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(posts).toBe(2);
    expect(deletes).toEqual([KEY]);
    const reads = vi.mocked(fetch).mock.calls.filter(([path, init]) =>
      path === '/api/v1/controller' && !init?.method);
    expect(reads).toHaveLength(3); // initial status, pre-claim status, post-grant status
    page.expectUndisturbed();
    expect(instances.flatMap((socket) => socket.sent)).not.toContain('{"type":"controller_heartbeat"}');
    page.host.dispose();
  });

  it('MOR-4646 disconnect while the status read is pending: no session request is sent', async () => {
    const page = await loadWithoutSession();
    const { systemController } = await import('$lib/runtime/system-controller');
    let land!: (response: Response) => void;
    statusAnswers.push(() => new Promise((resolve) => { land = resolve; }));
    await tick();
    expect(land).toBeTypeOf('function');
    expect(posts).toBe(1);
    await systemController.disconnect();
    land(controllerStatus());
    await vi.advanceTimersByTimeAsync(10_000);
    expect(posts).toBe(1);
    expect(page.controllerClient.session).toBe(false);
    expect(deletes).toEqual([]);
    page.host.dispose();
  });

  it.each([
    { press: 'hold', on: 'ptt_on', off: 'ptt_off' }, { press: 'lock', on: 'transmit_on', off: 'force_off' },
  ] as const)('a $press waiting for the microphone counts as a transmission', async ({ press, on, off }) => {
    const page = await loadWithoutSession();
    let micReady!: (failure: null) => void;
    h.startMic.mockReturnValue(new Promise((resolve) => { micReady = resolve; }));
    if (press === 'hold') page.tx.pttOn(); else page.tx.transmitOn();
    await vi.advanceTimersByTimeAsync(6000);
    expect(posts).toBe(1);
    micReady(null);
    await settle();
    expect(commands).toEqual([on]);
    page.expectUndisturbed();
    if (press === 'hold') page.tx.pttOff(); else page.tx.forceOff();
    await settle();
    expect(commands).toEqual([on, off]);
    await tick();
    page.expectLateSession();
    page.host.dispose();
  });

  it.each<{ what: string; now: Air }>([
    { what: 'another program keys the radio', now: { intent: { kind: 'rx' }, observedPtt: 'on' } },
    { what: 'a release is still owed', now: { ...RX, releaseRequired: true } },
  ])('asks nothing while $what', async ({ now }) => {
    const page = await loadWithoutSession();
    await page.airChanged(now);
    await vi.advanceTimersByTimeAsync(6000);
    expect(posts).toBe(1);
    page.expectUndisturbed();
    await page.airChanged(RX);
    await tick();
    page.expectLateSession();
    page.host.dispose();
  });
});

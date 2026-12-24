/**
 * MOR-6363: while the radio is away, a reconnect attempt that changes nothing
 * for the user neither empties the radio view nor reopens the scope channel.
 * When the radio answers again, another radio is selected, or the same radio
 * comes back with other abilities, both are renewed.
 *
 * Real: the whole App with the desktop layout, the transport, every store, the
 * scope controller, the resource host and the transmit host. Faked: only the
 * socket, `fetch`, the canvas, the audio device and the microphone.
 *
 * The frames and capabilities are what a station really publishes for an Icom
 * whose USB port disappeared and for a Yaesu whose port does not exist
 * (`tests/outage_ws_trace.py`). `tests/web/test_outage_ws_trace.py` proves that
 * further attempts differ from the first one in nothing but the generation,
 * which is what `publish` relies on.
 */
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';
import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';
import outageTrace from '$lib/transport/__tests__/fixtures/outage-ws-trace.json';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import { mockControllerGrant, mockLocalControllerStatus } from '../../tests/e2e/i18n/fixtures';
import '../skins/desktop-v2/DesktopSkin.svelte';

vi.hoisted(() => { vi.useFakeTimers(); });
afterAll(() => { vi.useRealTimers(); });

const h = vi.hoisted(() => ({
  tx: null as unknown,
  startMic: vi.fn(async (): Promise<string | null> => null),
}));

vi.mock('$lib/media/media-session', () => ({ initMediaSession() {}, destroyMediaSession() {} }));
vi.mock('$lib/audio/audio-manager', () => ({ audioManager: {
  onChange: () => () => {}, onTxAudioDied: () => () => {}, rxEnabled: false,
  setOperatorNotifier: vi.fn(), setControllerBinding: vi.fn(), destroy: vi.fn(),
  startRx: vi.fn(), stopRx: vi.fn(), stopTx: vi.fn(),
  getAppliedAudioConfig: () => null, setRxVolume: vi.fn(),
} }));
vi.mock('$lib/runtime/adapters/tx-adapter', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/adapters/tx-adapter')>();
  return { ...actual, getTxAudioControl: () => ({
    ...actual.getTxAudioControl(), startManagedTx: h.startMic, stopLocalAudio: () => {},
  }) };
});
// The real transmit host; the page's own controller is only handed out.
vi.mock('$lib/runtime/tx-controller/managed-app-host', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/tx-controller/managed-app-host')>();
  return { ...actual, provideManagedAppTxHost: (
    bindings: Parameters<typeof actual.provideManagedAppTxHost>[0],
  ) => {
    const host = actual.provideManagedAppTxHost(bindings);
    h.tx = actual.getManagedAppTxController();
    return host;
  } };
});

import App from '../App.svelte';
import { disconnectAll } from '$lib/transport/ws-client';
import { getRadioState } from '$lib/stores/radio.svelte';

// jsdom has no Web Animations; a notice only needs its transition to end.
Element.prototype.animate ??= function animate() {
  return { cancel() {}, finished: Promise.resolve(), onfinish: null } as unknown as Animation;
};

type Envelope = Record<string, unknown> & { data: Record<string, unknown> };
type Outage = { capabilities: Capabilities; away: Envelope; back: Envelope };
const outages = outageTrace as unknown as Record<'icom' | 'yaesu', Outage>;
const RADIOS = ['icom', 'yaesu'] as const;

const tx = () => h.tx as ManagedAppTxController;
const text = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
});
const transmitDocument = {
  schemaVersion: 1, sampledAt: '2026-12-24T00:00:00.000Z',
  managedTransmit: {
    status: 'available', intent: { kind: 'rx' }, releaseRequired: false, lastError: null,
    lastActuation: null, abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
  },
  txObservation: { observedPtt: 'off' },
};

let app: ReturnType<typeof mount> | undefined;
let served: Capabilities;
let revision = 0;
let holdCapabilities: Promise<void> | null = null;
let capabilityRequests = 0;
const transmitPosts: string[] = [];
/** Times the page showed no radio view after having shown one. */
let emptied = 0;
/** Times an open scope socket of the page was closed. */
let scopeCloses = 0;
let viewShown = false;
let observer: MutationObserver;

const isScope = (socket: MockWebSocket) => new URL(socket.url, 'http://x').pathname === '/api/v1/scope';
const control = () => instances.filter((socket) =>
  new URL(socket.url, 'http://x').pathname === '/api/v1/ws').at(-1)!;
const openScopes = () => instances.filter((socket) =>
  isScope(socket) && socket.readyState === MockWebSocket.OPEN);
const waterfall = () => document.querySelector('[data-testid="centre-audio-waterfall-clip"]');
/** The operating controls: a page without a radio view keeps only its frame. */
const controls = () => document.querySelectorAll('.radio-layout button').length;
let fullView = 0;

function watchView(): void {
  const shown = fullView === 0 ? controls() > 0 : controls() > fullView / 2;
  if (viewShown && !shown) emptied += 1;
  viewShown = shown;
}

async function settle(): Promise<void> {
  for (let turn = 0; turn < 4; turn += 1) {
    await vi.advanceTimersByTimeAsync(20);
    await tick();
    flushSync();
  }
}

/** One provider generation as the station publishes it. */
async function publish(
  outage: Outage, state: 'away' | 'back', generation: number, capabilities = outage.capabilities,
): Promise<void> {
  served = { ...capabilities, providerGeneration: generation };
  const envelope = structuredClone(outage[state]);
  revision += 1;
  for (const record of [envelope, envelope.data]) {
    record.providerGeneration = generation;
    record.revision = record.stateRevision = record.observationSeq = record.freshnessRevision = revision;
    record.healthRevision = revision;
  }
  envelope.data.publicStateSeq = envelope.transportSeq = revision;
  control().simulateMessage(JSON.stringify({ type: 'state_update', data: envelope }));
  await settle();
}

async function openPage(outage: Outage, state: 'away' | 'back'): Promise<void> {
  served = { ...outage.capabilities, providerGeneration: 1 };
  app = mount(App, { target: document.body });
  await vi.waitFor(() => expect(control()).toBeDefined());
  await settle();
  await publish(outage, state, 1);
  await vi.waitFor(() => { flushSync(); expect(controls()).toBeGreaterThan(20); }, { timeout: 10_000 });
  await settle();
  expect(openScopes()).toHaveLength(1);
  fullView = controls();
  viewShown = true;
  emptied = 0;
  scopeCloses = 0;
  observer = new MutationObserver(watchView);
  observer.observe(document.body, { childList: true, subtree: true });
}

beforeEach(() => {
  instances.length = 0; transmitPosts.length = 0;
  revision = 0; fullView = 0; viewShown = false; holdCapabilities = null; h.tx = null;
  h.startMic.mockReset().mockResolvedValue(null);
  localStorage.clear();
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1400 });
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
  vi.stubGlobal('WebSocket', class extends MockWebSocket {
    static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
    constructor(url: string, protocols: string | string[] = []) {
      super(url, protocols);
      this.answersPings = true;
      queueMicrotask(() => { if (this.readyState === MockWebSocket.CONNECTING) this.simulateOpen(); });
    }
    send(data: string) {
      super.send(data);
      if ((JSON.parse(data) as { type: string }).type === 'controller_heartbeat') {
        this.simulateMessage(JSON.stringify({
          type: 'controller_heartbeat', generation: mockControllerGrant.generation }));
      }
    }
    close(code?: number, reason?: string) {
      if (isScope(this) && this.readyState === MockWebSocket.OPEN) scopeCloses += 1;
      super.close(code, reason);
    }
  });
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(function (this: HTMLCanvasElement) {
    return new Proxy({ canvas: this, measureText: () => ({ width: 0 }),
      createImageData: (w: number, height: number) => ({ data: new Uint8ClampedArray(w * height * 4) }) },
    { get: (target, key) => key in target ? Reflect.get(target, key) : () => {} }) as unknown as CanvasRenderingContext2D;
  });
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, 'http://x').pathname;
    if (path.endsWith('/capabilities')) {
      capabilityRequests += 1;
      const answer = served;
      if (holdCapabilities) await holdCapabilities;
      return text(answer);
    }
    if (path.endsWith('/controller')) return init?.method === 'POST'
      ? text(mockControllerGrant, 201) : text(mockLocalControllerStatus);
    if (path.endsWith('/managed-transmit/command')) {
      transmitPosts.push((JSON.parse(String(init?.body)) as { operation: string }).operation);
      return text(transmitDocument);
    }
    if (path.endsWith('/managed-transmit')) return text(transmitDocument);
    if (path.endsWith('/info')) return text({ version: 'test', revision: 1, updatedAt: '2026-01-01T00:00:00Z', uptime: 0 });
    return text({});
  }));
});

afterEach(async () => {
  observer?.disconnect();
  if (app) { await unmount(app); app = undefined; }
  disconnectAll();
  document.body.replaceChildren();
  vi.restoreAllMocks(); vi.unstubAllGlobals();
});

describe.each(RADIOS)('MOR-6363 %s away', (radio) => {
  const outage = outages[radio];

  it('five attempts empty nothing and leave the scope channel open', async () => {
    await openPage(outage, 'away');
    const history = waterfall();
    expect(history).not.toBeNull();
    for (let generation = 2; generation <= 6; generation += 1) {
      await publish(outage, 'away', generation);
      expect(getRadioState()?.providerGeneration).toBe(generation);
    }
    expect({ emptied, scopeCloses }).toEqual({ emptied: 0, scopeCloses: 0 });
    expect(openScopes()).toHaveLength(1);
    expect(waterfall()).toBe(history);
  }, 30_000);

  it('the radio returns: view and scope channel are renewed once', async () => {
    await openPage(outage, 'away');
    await publish(outage, 'away', 2);
    await publish(outage, 'away', 3);
    await publish(outage, 'back', 3);
    expect({ emptied, scopeCloses }).toEqual({ emptied: 1, scopeCloses: 1 });
    expect((getRadioState() as ServerState).connection.radioReady).toBe(true);
    expect(controls()).toBeGreaterThan(fullView / 2);
    expect(openScopes()).toHaveLength(1);

    // Further states of the returned radio renew nothing.
    await publish(outage, 'back', 3);
    expect({ emptied, scopeCloses }).toEqual({ emptied: 1, scopeCloses: 1 });
  }, 30_000);

  it('the radio returns on a generation of its own: renewed once', async () => {
    await openPage(outage, 'away');
    await publish(outage, 'away', 2);
    await publish(outage, 'back', 3);
    expect({ emptied, scopeCloses }).toEqual({ emptied: 1, scopeCloses: 1 });
    expect((getRadioState() as ServerState).connection.radioReady).toBe(true);
    expect(openScopes()).toHaveLength(1);
  }, 30_000);

  it('the same radio with other abilities: renewed at once, still away', async () => {
    await openPage(outage, 'away');
    await publish(outage, 'away', 2);
    const others = { ...outage.capabilities, antennas: (outage.capabilities.antennas ?? 0) + 1 };
    const asked = capabilityRequests;
    await publish(outage, 'away', 3, others);
    expect(capabilityRequests - asked).toBe(1);
    expect({ emptied, scopeCloses }).toEqual({ emptied: 1, scopeCloses: 1 });
    expect(getRadioState()?.providerGeneration).toBe(3);

    // And those abilities are the new normal.
    await publish(outage, 'away', 4, others);
    expect({ emptied, scopeCloses }).toEqual({ emptied: 1, scopeCloses: 1 });
  }, 30_000);
});

describe('MOR-6363 leaving the kept view', () => {
  it('another radio is selected while the first one is away: renewed', async () => {
    await openPage(outages.icom, 'away');
    await publish(outages.icom, 'away', 2);
    await publish(outages.yaesu, 'away', 3);
    expect({ emptied, scopeCloses }).toEqual({ emptied: 1, scopeCloses: 1 });
    expect(getRadioState()?.providerGeneration).toBe(3);
  }, 30_000);

  it('a working radio replaced by a new generation: renewed as before', async () => {
    await openPage(outages.icom, 'back');
    await publish(outages.icom, 'back', 2);
    expect({ emptied, scopeCloses }).toEqual({ emptied: 1, scopeCloses: 1 });
  }, 30_000);

  it('a radio that stops answering on an open port changes neither, nor does its answer', async () => {
    // MOR-5777: switched off by its button, the port stays open and no new
    // generation begins, so there is no view to keep and none to renew.
    await openPage(outages.icom, 'back');
    await publish(outages.icom, 'away', 1);
    await publish(outages.icom, 'back', 1);
    expect({ emptied, scopeCloses }).toEqual({ emptied: 0, scopeCloses: 0 });
  }, 30_000);

  it('drops a transmit start still waiting for the microphone as soon as an attempt begins', async () => {
    await openPage(outages.icom, 'back');
    await vi.waitFor(() => expect(tx().snapshot().fresh).toBe(true));
    let openMicrophone = () => {};
    h.startMic.mockImplementation(() => new Promise((resolve) => { openMicrophone = () => resolve(null); }));
    tx().transmitOn();
    expect(h.startMic).toHaveBeenCalledTimes(1);

    // The link degrades, then a retry begins whose description is slow to come.
    await publish(outages.icom, 'away', 1);
    let release = () => {};
    holdCapabilities = new Promise((resolve) => { release = resolve; });
    await publish(outages.icom, 'away', 2);
    expect(emptied).toBe(0);
    openMicrophone();
    await settle();
    expect(transmitPosts).toEqual([]);

    // The radio returns: nothing is made up for.
    release();
    holdCapabilities = null;
    await settle();
    await publish(outages.icom, 'back', 2);
    await settle();
    expect(transmitPosts).toEqual([]);
  }, 30_000);
});

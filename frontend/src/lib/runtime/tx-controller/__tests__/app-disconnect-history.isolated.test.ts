import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';
import { connect, disconnect } from '$lib/transport/ws-client';
import { getRadioState, setRadioState } from '$lib/stores/radio.svelte';
import { getCapabilities, setCapabilities } from '$lib/stores/capabilities.svelte';
import { invalidateManagedTransmit, managedTransmitIsStale } from '$lib/stores/managed-transmit.svelte';
import {
  ManagedTxAuthorityRefreshGate, refreshManagedTxAuthority,
} from '../authority-refresh-key';
import ManagedAppTxHostProbe, {
  capturedTxController, capturedTxHost, resetCapturedTxHost,
} from './support/ManagedAppTxHostProbe.svelte';
import type { Capabilities } from '$lib/types/capabilities';
import type { ReceiverState, ServerState } from '$lib/types/state';
import type { ManagedTransmitDocument } from '$lib/types/managed-transmit';

// MOR-4934 regression (review round 2): a fresh snapshot, then a REAL
// control disconnect. The socket close drives the real ws-client drop
// handler (`resetRadioState()`), the radio store goes null, and the exact
// function App.svelte's effect calls hands the real host generation
// `null`. No mock sits on that path: only the WebSocket constructor and
// the global `fetch` (managed-transmit snapshot) are faked.

let sampled = 0;
const freshDocument = (): ManagedTransmitDocument => ({
  schemaVersion: 1,
  sampledAt: new Date(Date.UTC(2026, 10, 28, 0, 0, ++sampled)).toISOString(),
  managedTransmit: {
    status: 'available', intent: { kind: 'rx' }, releaseRequired: false, lastError: null,
    lastActuation: null, abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
  },
  txObservation: { observedPtt: 'off' },
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((yes) => { resolve = yes; });
  return { promise, resolve };
}

const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>();
let pendingSnapshot: ReturnType<typeof deferred<ManagedTransmitDocument>> | null = null;

function makeCapabilities(providerGeneration: number): Capabilities {
  return {
    model: 'TEST', scope: false, audio: false, tx: true, capabilities: ['tx'],
    receivers: 1, vfoScheme: 'single', freqRanges: [], modes: [], filters: [],
    audioConfig: { sampleRate: 48_000, channels: 1, codecs: [] },
    webrtc: { available: false, enabled: false }, txBands: null,
    audioTx: true, audioTxRequiredModInputSource: null,
    stateContractVersion: 1, providerGeneration,
  } as unknown as Capabilities;
}

function makeReceiver(overrides: Partial<ReceiverState> = {}): ReceiverState {
  return {
    freqHz: 14074000, mode: 'USB', filter: 1, dataMode: 0, sMeter: 0, att: 0,
    preamp: 0, nb: false, nr: false, afLevel: 128, rfGain: 128, squelch: 0,
    ...overrides,
  };
}

function makeState(providerGeneration: number, revision: number): ServerState {
  return {
    revision, stateRevision: revision, freshnessRevision: revision,
    healthRevision: 1, observationSeq: revision,
    updatedAt: '2026-06-03T00:00:00Z', active: 'MAIN', ptt: false, split: false,
    dualWatch: false, tunerStatus: 0, main: makeReceiver(),
    sub: makeReceiver({ freqHz: 7074000 }),
    connection: { rigConnected: true, radioReady: true, controlConnected: true },
    stateContractVersion: 1, providerGeneration,
    txTarget: { status: 'unknown', reason: 'not-observed' },
  } as unknown as ServerState;
}

const flush = async () => {
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
};

describe('MOR-4934 App disconnect history (real ws drop -> App effect -> real host)', () => {
  let originalWebSocket: typeof WebSocket;
  let component: ReturnType<typeof mount> | null = null;
  let target: HTMLDivElement | null = null;

  beforeEach(() => {
    vi.useFakeTimers();
    instances.length = 0;
    sampled = 0;
    pendingSnapshot = null;
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the fake as the global WebSocket constructor
    globalThis.WebSocket = MockWebSocket;
    fetchMock.mockReset().mockImplementation(async () => {
      const document = pendingSnapshot ? await pendingSnapshot.promise : freshDocument();
      return { ok: true, status: 200, json: async () => document } as Response;
    });
    vi.stubGlobal('fetch', fetchMock);
    invalidateManagedTransmit();
    resetCapturedTxHost();
    document.body.innerHTML = '';
  });

  afterEach(async () => {
    if (component) await unmount(component);
    component = null;
    target?.remove();
    disconnect();
    globalThis.WebSocket = originalWebSocket;
    vi.unstubAllGlobals();
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  it('keeps the fault line through a real disconnect and same-generation reconnect until recovery, and resets it for a different generation', async () => {
    // Real host + real controller, provided exactly as App provides it.
    target = document.createElement('div');
    document.body.appendChild(target);
    component = mount(ManagedAppTxHostProbe, { target });
    flushSync();
    const host = capturedTxHost()!;
    const controller = capturedTxController()!;
    expect(host).not.toBeNull();
    expect(controller).not.toBeNull();

    // The App effect, driven through its exact exported function with the
    // live stores App reads (`runtime.state` is `radio.current`,
    // `runtime.caps` is the capabilities store).
    const gate = new ManagedTxAuthorityRefreshGate();
    const runAppEffect = () => refreshManagedTxAuthority(
      host, gate, true, getRadioState(), getCapabilities(),
    );

    // Startup, before the first fresh snapshot: no fault line.
    expect(controller.snapshot()).toMatchObject({ fresh: false, everFresh: false, refusedStalePress: false });

    // Fresh snapshot on generation 3, over the real control socket.
    expect(setCapabilities(makeCapabilities(3))).toBe(true);
    expect(setRadioState(makeState(3, 1))).toBe(true);
    runAppEffect();
    connect('ws://test/api/v1/ws');
    const socket0 = instances[0];
    socket0.simulateOpen();
    await flush();
    expect(controller.snapshot()).toMatchObject({ fresh: true, everFresh: true, refusedStalePress: false });
    expect(managedTransmitIsStale()).toBe(false);

    // Real disconnect: closing the fake socket runs the real ws-client
    // close path, whose control-channel handler calls resetRadioState().
    socket0.simulateClose();
    expect(getRadioState()).toBeNull();
    expect(getCapabilities()).toBeNull();
    runAppEffect();
    await flush();
    // The fault line (`everFresh` while stale) must survive generation-null.
    expect(controller.snapshot()).toMatchObject({ fresh: false, everFresh: true, refusedStalePress: false });
    expect(managedTransmitIsStale()).toBe(true);

    // Reconnect with the SAME generation; recovery snapshot still in flight.
    pendingSnapshot = deferred<ManagedTransmitDocument>();
    await vi.advanceTimersByTimeAsync(1_500);
    expect(instances.length).toBe(2);
    const socket1 = instances[1];
    socket1.simulateOpen();
    expect(setCapabilities(makeCapabilities(3))).toBe(true);
    expect(setRadioState(makeState(3, 2))).toBe(true);
    runAppEffect();
    await flush();
    // Until recovery lands, the line stays.
    expect(controller.snapshot()).toMatchObject({ fresh: false, everFresh: true, refusedStalePress: false });

    pendingSnapshot.resolve(freshDocument());
    pendingSnapshot = null;
    await flush();
    expect(controller.snapshot()).toMatchObject({ fresh: true, everFresh: true, refusedStalePress: false });

    // Drop again, then reconnect with a DIFFERENT generation: history resets.
    socket1.simulateClose();
    expect(getRadioState()).toBeNull();
    runAppEffect();
    await flush();
    expect(controller.snapshot()).toMatchObject({ fresh: false, everFresh: true, refusedStalePress: false });

    pendingSnapshot = deferred<ManagedTransmitDocument>();
    await vi.advanceTimersByTimeAsync(1_500);
    expect(instances.length).toBe(3);
    const socket2 = instances[2];
    socket2.simulateOpen();
    expect(setCapabilities(makeCapabilities(5))).toBe(true);
    expect(setRadioState(makeState(5, 3))).toBe(true);
    runAppEffect();
    await flush();
    expect(controller.snapshot()).toMatchObject({ fresh: false, everFresh: false, refusedStalePress: false });

    pendingSnapshot.resolve(freshDocument());
    pendingSnapshot = null;
    await flush();
    expect(controller.snapshot()).toMatchObject({ fresh: true, everFresh: true, refusedStalePress: false });
  });
});

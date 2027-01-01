/**
 * Unit tests for FrontendRuntime.bootstrap().
 *
 * Uses vi.mock to stub transport + store modules.  This file lives in the
 * `isolated` vitest project (see vite.config.ts) so its mocks don't leak
 * into the shared module cache used by the `fast` project.
 */

import { scopeWire } from './scope-wire-fixture';
import { readFileSync } from 'node:fs';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { flushSync } from 'svelte';
import { validateCapabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import stateWireGoldens from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';
// @ts-expect-error -- Svelte does not publish types for its test-only effect harness.
import { effect_root, render_effect } from 'svelte/internal/client';

// ── Mock transport and store modules before importing the runtime ──

const controller = vi.hoisted(() => ({
  remote: false, active: true, epoch: 7,
  prepare: vi.fn(async (_signal?: AbortSignal) => {}),
  waitForPrimary: vi.fn(async () => {}), release: vi.fn(async () => {}),
  lose: vi.fn(), onLoss: vi.fn((_callback: () => void) => vi.fn()),
  onChange: vi.fn((_callback: () => void) => vi.fn()),
  current: vi.fn(() => true), protocols: vi.fn(() => ['rigplane-controller-v1.fake']),
  assertHostAction: vi.fn(),
}));
vi.mock('$lib/transport/controller-client', async (original) => ({
  ...await original<typeof import('$lib/transport/controller-client')>(),
  controllerClient: controller,
}));

vi.mock('$lib/transport/http-client', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/transport/http-client')>(),
  fetchCapabilities: vi.fn(),
  fetchInfo: vi.fn().mockResolvedValue({}),
  fetchMemoryPage: vi.fn(),
}));

vi.mock('$lib/transport/ws-client', () => ({
  connect: vi.fn(),
  sendRaw: vi.fn(),
  sendCommand: vi.fn(),
  disconnect: vi.fn(),
  disconnectAll: vi.fn(),
  reconnectAll: vi.fn(),
  isConnected: vi.fn(() => false),
  onMessage: vi.fn(() => () => {}),
  addMessageHandler: vi.fn(() => () => {}),
  getChannel: vi.fn(),
  getControlSession: vi.fn(() => ({ state: 'disconnected', epoch: 0 })),
  onControlSessionTransition: vi.fn(() => () => {}),
  emitLocalNotification: vi.fn(),
}));
vi.mock('$lib/runtime/commands/radio-intents', () => ({
  dispatchRadioIntent: vi.fn(() => ({ id: 'test-lifecycle', status: 'pending' })),
  currentControlSessionEpoch: vi.fn(() => controller.epoch),
  isNormalizedLevel: (value: unknown) =>
    typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1,
}));

vi.mock('$lib/stores/capabilities.svelte', () => ({
  getCapabilities: vi.fn(() => null),
  capabilitiesMatchGeneration: vi.fn(() => false),
  setCapabilities: vi.fn(),
  subscribeCapabilities: vi.fn(),
  hasSpectrum: vi.fn(() => false),
  hasAnyScope: vi.fn(() => false),
}));

vi.mock('$lib/stores/radio.svelte', () => ({
  radio: { current: null },
  subscribeRadioState: vi.fn(),
  resetRadioState: vi.fn(),
  // `panel-commands.ts` (a frozen A09b seam) reads these directly.
  getRadioState: vi.fn(() => null),
  getActiveReceiver: vi.fn(() => null),
}));

vi.mock('$lib/stores/connection.svelte', () => ({
  getConnectionStatus: vi.fn(() => 'disconnected'),
  isConnected: vi.fn(() => false),
  getWsConnected: vi.fn(() => false),
  isAudioConnected: vi.fn(() => false),
  isStale: vi.fn(() => false),
  isReconnecting: vi.fn(() => false),
  getRadioStatus: vi.fn(() => ''),
  getRadioPowerOn: vi.fn(() => null),
  setWsConnected: vi.fn(),
  setRadioStatus: vi.fn(),
  setReconnecting: vi.fn(),
  setRadioPowerOn: vi.fn(),
  setRigConnected: vi.fn(),
  setRadioReady: vi.fn(),
  setControlConnected: vi.fn(),
  markStateUpdated: vi.fn(),
  markScopeFrame: vi.fn(),
}));

vi.mock('$lib/stores/audio.svelte', () => ({
  getAudioState: vi.fn(() => ({})),
  getRxAudioTargetSnapshot: vi.fn(() => Object.freeze({ muted: false, rxEnabled: false })),
  subscribeRxAudioTarget: vi.fn(),
  setVolume: vi.fn(),
  setMuted: vi.fn(),
  toggleMute: vi.fn(),
  // The real SystemController (loaded via importActual below) imports the
  // MOR-3753 error setters; without them its disconnect paths throw on the
  // mock. Vitest factory mocks throw on access to an undefined export.
  setRxError: vi.fn(),
  setRxAttemptFailed: vi.fn(),
  setTxError: vi.fn(),
}));

vi.mock('$lib/audio/audio-manager', () => ({
  audioManager: {
    rxEnabled: false,
    startRx: vi.fn(),
    stopRx: vi.fn(),
    startTx: vi.fn(),
    stopTx: vi.fn(),
    setRxVolume: vi.fn(),
    setAudioConfig: vi.fn(),
    setOperatorNotifier: vi.fn(),
    setControllerBinding: vi.fn(),
    destroy: vi.fn(),
    onChange: vi.fn(() => () => {}),
    notifyControlConnected: vi.fn(),
  },
}));

vi.mock('$lib/media/media-session', () => ({
  initMediaSession: vi.fn(),
  destroyMediaSession: vi.fn(),
}));

vi.mock('../adapters/mod-input-auto.svelte', () => ({
  clearLegacyPendingModInputRestore: vi.fn(),
}));

// system-controller uses imports from above mocks — provide a lightweight stub
vi.mock('./system-controller', async () => {
  const { systemController: _sc } = await vi.importActual<typeof import('../system-controller')>(
    '../system-controller',
  );
  return { systemController: _sc };
});

// ── Import modules under test after mocks are hoisted ──

import { fetchCapabilities, fetchMemoryPage } from '$lib/transport/http-client';
import { connect, disconnectAll, getChannel, getControlSession, onControlSessionTransition, onMessage, sendRaw, emitLocalNotification } from '$lib/transport/ws-client';
import { capabilitiesMatchGeneration, getCapabilities, setCapabilities, subscribeCapabilities } from '$lib/stores/capabilities.svelte';
import { getRadioState, radio, subscribeRadioState } from '$lib/stores/radio.svelte';
import { audioManager } from '$lib/audio/audio-manager';
import { getRxAudioTargetSnapshot, subscribeRxAudioTarget } from '$lib/stores/audio.svelte';
import { clearLegacyPendingModInputRestore } from '../adapters/mod-input-auto.svelte';
import { PresentationResourceHost } from '../resource-host';
import { presentationResources } from '../frontend-runtime';
import { scopeController } from '../scope-controller.svelte';
import { makeRxAudioHandlers, makeVfoHandlers } from '../commands/panel-commands';
import { dispatchRadioIntent } from '../commands/radio-intents';

// The runtime singleton injects its operator notifier during construction,
// which happens at the import above. Capture the injected sink here so the
// wiring test below survives later vi.clearAllMocks() calls.
const injectedOperatorNotifier = (audioManager.setOperatorNotifier as ReturnType<typeof vi.fn>)
  .mock.calls[0]?.[0] as ((level: 'error', message: string, code: string) => void) | undefined;

// FrontendRuntime is a singleton — re-import fresh each time via a factory helper
// so we can reset _bootstrapCleanup and _bootstrapInFlight between tests.
async function freshRuntime() {
  // Dynamic import after vi.mock registrations ensures mocks are active.
  const mod = await import('../frontend-runtime');
  // Reset private state between tests by casting to access both sentinels
  const rt = mod.runtime as unknown as {
    _bootstrapCleanup: null;
    _bootstrapInFlight: null;
    _rxAudioLease: null;
    _ended: boolean;
    _dxSubscribers: Map<number, unknown>;
    _dxControlUnsubscribe: (() => void) | null;
    _capabilitiesUnsubscribe: (() => void) | null;
  };
  rt._dxControlUnsubscribe?.();
  rt._capabilitiesUnsubscribe?.();
  rt._dxSubscribers?.clear();
  rt._bootstrapCleanup = null;
  rt._bootstrapInFlight = null;
  rt._rxAudioLease = null;
  rt._ended = false;
  rt._dxControlUnsubscribe = null;
  rt._capabilitiesUnsubscribe = null;
  return mod.runtime;
}

it('delegates memory-page requests, cancellation, replies and failures', async () => {
  const runtime = await freshRuntime();
  const request = { group: 7, start: 25, count: 25 };
  const signal = new AbortController().signal;
  const page: Awaited<ReturnType<typeof fetchMemoryPage>> = {
    addressing: 'group_channel', group: 7, recall: true, entries: [],
    groups: { first: 0, last: 99 }, channels: { first: 0, last: 99 },
  };
  vi.mocked(fetchMemoryPage).mockResolvedValueOnce(page);
  await expect(runtime.fetchMemoryPage(request, signal)).resolves.toBe(page);
  expect(fetchMemoryPage).toHaveBeenLastCalledWith(request, signal);
  const error = new Error('fetchMemoryPage: 503');
  vi.mocked(fetchMemoryPage).mockRejectedValueOnce(error);
  await expect(runtime.fetchMemoryPage(request, signal)).rejects.toBe(error);
});

describe('FrontendRuntime control-session facade (MOR-1723)', () => {
  it('reads through and directly delegates its disposer without transport effects', async () => {
    const runtime = await freshRuntime();
    vi.mocked(getControlSession).mockReturnValueOnce({ state: 'connected', epoch: 3 }).mockReturnValueOnce({ state: 'reconnecting', epoch: 4 });
    expect(runtime.controlSession).toEqual({ state: 'connected', epoch: 3 });
    expect(runtime.controlSession).toEqual({ state: 'reconnecting', epoch: 4 });
    const disposer = vi.fn(); vi.mocked(onControlSessionTransition).mockReturnValueOnce(disposer);
    const handler = vi.fn(); expect(runtime.subscribeControlSession(handler)).toBe(disposer);
    expect(onControlSessionTransition).toHaveBeenCalledWith(handler);
    expect(connect).not.toHaveBeenCalled(); expect(sendRaw).not.toHaveBeenCalled();
  });

  it('fans in every state, capability, session, and RX target publication synchronously and disposes once', async () => {
    const runtime = await freshRuntime();
    const initialState = { stateRevision: 1 } as any;
    const initialCaps = { providerGeneration: 7 } as any;
    const initialSession = { state: 'connected' as const, epoch: 4 };
    const initialRxAudioTarget = Object.freeze({ muted: false, rxEnabled: false });
    radio.current = initialState;
    vi.mocked(getCapabilities).mockReturnValue(initialCaps);
    vi.mocked(getControlSession).mockReturnValue(initialSession);
    vi.mocked(getRxAudioTargetSnapshot).mockReturnValue(initialRxAudioTarget);

    let stateSubscriber!: Parameters<typeof subscribeRadioState>[0];
    let capabilitySubscriber!: Parameters<typeof subscribeCapabilities>[0];
    let sessionSubscriber!: (next: { state: 'connected' | 'reconnecting'; epoch: number }) => void;
    let rxAudioTargetSubscriber!: Parameters<typeof subscribeRxAudioTarget>[0];
    const stopState = vi.fn();
    const stopCapabilities = vi.fn();
    const stopSession = vi.fn();
    const stopRxAudioTarget = vi.fn();
    vi.mocked(subscribeRadioState).mockImplementation((subscriber) => {
      stateSubscriber = subscriber;
      subscriber(initialState);
      return stopState;
    });
    vi.mocked(subscribeCapabilities).mockImplementation((subscriber) => {
      capabilitySubscriber = subscriber;
      subscriber(initialCaps);
      return stopCapabilities;
    });
    vi.mocked(onControlSessionTransition).mockImplementation((subscriber) => {
      sessionSubscriber = subscriber as typeof sessionSubscriber;
      return stopSession;
    });
    vi.mocked(subscribeRxAudioTarget).mockImplementation((subscriber) => {
      rxAudioTargetSubscriber = subscriber;
      subscriber(initialRxAudioTarget);
      return stopRxAudioTarget;
    });

    const subscriber = vi.fn();
    const stop = runtime.subscribeControlAuthority(subscriber);
    expect(subscriber).toHaveBeenCalledTimes(1);
    expect(subscriber).toHaveBeenLastCalledWith({
      state: initialState,
      caps: initialCaps,
      session: initialSession,
      rxAudioTarget: initialRxAudioTarget,
    });

    const middleCaps = { providerGeneration: 7, topology: 'B' } as any;
    const finalCaps = { providerGeneration: 7, revision: 2 } as any;
    vi.mocked(getCapabilities).mockReturnValue(middleCaps);
    capabilitySubscriber(middleCaps);
    vi.mocked(getCapabilities).mockReturnValue(finalCaps);
    capabilitySubscriber(finalCaps);
    expect(subscriber.mock.calls.slice(-2).map(([publication]) => publication.caps)).toEqual([
      middleCaps,
      finalCaps,
    ]);

    const nextState = { stateRevision: 2 } as any;
    radio.current = nextState;
    stateSubscriber(nextState);
    vi.mocked(getControlSession).mockReturnValue({ state: 'reconnecting', epoch: 5 });
    sessionSubscriber({ state: 'reconnecting', epoch: 5 });
    expect(subscriber).toHaveBeenNthCalledWith(4, {
      state: nextState,
      caps: finalCaps,
      session: initialSession,
      rxAudioTarget: initialRxAudioTarget,
    });
    expect(subscriber).toHaveBeenNthCalledWith(5, {
      state: nextState,
      caps: finalCaps,
      session: { state: 'reconnecting', epoch: 5 },
      rxAudioTarget: initialRxAudioTarget,
    });

    const mutedTarget = Object.freeze({ muted: true, rxEnabled: false });
    const liveTarget = Object.freeze({ muted: false, rxEnabled: true });
    vi.mocked(getRxAudioTargetSnapshot).mockReturnValue(mutedTarget);
    rxAudioTargetSubscriber(mutedTarget);
    vi.mocked(getRxAudioTargetSnapshot).mockReturnValue(liveTarget);
    rxAudioTargetSubscriber(liveTarget);
    vi.mocked(getRxAudioTargetSnapshot).mockReturnValue(initialRxAudioTarget);
    rxAudioTargetSubscriber(initialRxAudioTarget);
    expect(subscriber.mock.calls.slice(-3).map(([publication]) => publication.rxAudioTarget)).toEqual([
      mutedTarget,
      liveTarget,
      initialRxAudioTarget,
    ]);
    expect(subscriber).toHaveBeenLastCalledWith({
      state: nextState,
      caps: finalCaps,
      session: { state: 'reconnecting', epoch: 5 },
      rxAudioTarget: initialRxAudioTarget,
    });

    stop();
    stop();
    expect(stopState).toHaveBeenCalledTimes(1);
    expect(stopCapabilities).toHaveBeenCalledTimes(1);
    expect(stopSession).toHaveBeenCalledTimes(1);
    expect(stopRxAudioTarget).toHaveBeenCalledTimes(1);
    stateSubscriber(nextState);
    capabilitySubscriber(finalCaps);
    sessionSubscriber({ state: 'connected', epoch: 6 });
    rxAudioTargetSubscriber(initialRxAudioTarget);
    expect(subscriber).toHaveBeenCalledTimes(8);
    radio.current = null;
    vi.mocked(getCapabilities).mockReturnValue(null);
    vi.mocked(getControlSession).mockReturnValue({ state: 'disconnected', epoch: 0 });
  });

  it('cleans up earlier authority sources when RX target subscription setup fails', async () => {
    const runtime = await freshRuntime();
    const stopState = vi.fn();
    const stopCapabilities = vi.fn();
    const failure = new Error('RX target subscribe failed');
    vi.mocked(subscribeRadioState).mockReturnValue(stopState);
    vi.mocked(subscribeCapabilities).mockReturnValue(stopCapabilities);
    vi.mocked(subscribeRxAudioTarget).mockImplementation(() => { throw failure; });

    expect(() => runtime.subscribeControlAuthority(vi.fn())).toThrow(failure);
    expect(stopCapabilities).toHaveBeenCalledTimes(1);
    expect(stopState).toHaveBeenCalledTimes(1);
    vi.mocked(subscribeRadioState).mockImplementation(() => () => {});
    vi.mocked(subscribeRxAudioTarget).mockImplementation(() => () => {});
    vi.mocked(getCapabilities).mockReturnValue(null);
  });

  it('cleans up every authority source when the initial complete publication fails', async () => {
    const runtime = await freshRuntime();
    const stops = [vi.fn(), vi.fn(), vi.fn(), vi.fn()];
    vi.mocked(subscribeRadioState).mockReturnValue(stops[0]!);
    vi.mocked(subscribeCapabilities).mockReturnValue(stops[1]!);
    vi.mocked(subscribeRxAudioTarget).mockReturnValue(stops[2]!);
    vi.mocked(onControlSessionTransition).mockReturnValue(stops[3]!);
    const failure = new Error('initial publication failed');

    expect(() => runtime.subscribeControlAuthority(() => { throw failure; })).toThrow(failure);
    expect(stops.every((stop) => stop.mock.calls.length === 1)).toBe(true);

    vi.mocked(subscribeRadioState).mockImplementation(() => () => {});
    vi.mocked(subscribeRxAudioTarget).mockImplementation(() => () => {});
    vi.mocked(onControlSessionTransition).mockImplementation(() => () => {});
  });
});

// ── Fixtures ──

const fakeCaps = {
  modes: ['USB', 'LSB'],
  scope: true,
  audio: true,
  capabilities: ['audio'],
  receivers: 1,
  vfoScheme: 'ab',
  scopeSource: 'audio_fft',
  audioFftAvailable: true,
  stateContractVersion: 1,
  providerGeneration: 0,
} as any;

function configureAcceptedCapabilities(caps: any = fakeCaps): void {
  (subscribeCapabilities as ReturnType<typeof vi.fn>).mockImplementation((listener) => {
    listener(caps);
    return vi.fn();
  });
}
const deferred = <T>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
};
const settle = async () => { await Promise.resolve(); await Promise.resolve(); };
function makeScopeChannel() {
  const binary = new Set<(data: ArrayBuffer) => void>();
  const states = new Set<(state: any) => void>();
  let state = 'disconnected';
  return {
    get state() { return state; },
    sessionEpoch: 1, sendRaw: vi.fn(() => true), onMessage: () => () => {},
    connect: vi.fn(), disconnect: vi.fn(),
    onBinary: vi.fn((handler) => { binary.add(handler); return () => binary.delete(handler); }),
    onStateChange: vi.fn((handler) => { states.add(handler); return () => states.delete(handler); }),
    setState(next: any) { state = next; for (const handler of states) handler(next); },
    frame() {
      const data = scopeWire({ sourceId: 'radio', viewStartHz: 14_100_000, viewEndHz: 14_200_000 });
      for (const handler of binary) handler(data);
    },
  };
}
describe('PresentationResourceHost', () => {
  it('rearms only after abandoned start cleanup settles and rejects the old lease', async () => {
    const first = deferred<object>(), disposed = deferred<void>();
    const oldHandle = {}, freshHandle = {};
    const driver = {
      start: vi.fn().mockReturnValueOnce(first.promise).mockResolvedValue(freshHandle),
      stop: vi.fn(async () => {}), dispose: vi.fn(() => disposed.promise),
    };
    const host = new PresentationResourceHost<object>('session');
    host.configure('hardware-scope', { available: true, selected: true, driver });
    const oldLease = host.acquire('hardware-scope', 'old');
    await settle();
    const ending = host.teardown();
    let ready = false;
    const next = host.rearm().then(() => { ready = true; });
    first.resolve(oldHandle);
    await vi.waitFor(() => expect(driver.dispose).toHaveBeenCalledWith(oldHandle));
    expect(ready).toBe(false);
    expect(() => host.acquire('hardware-scope', 'premature')).toThrow('torn down');
    disposed.resolve();
    await Promise.all([ending, next]);
    host.acquire('hardware-scope', 'fresh');
    await settle();
    expect(host.release(oldLease)).toBe(false);
    expect(host.snapshot('hardware-scope').activeHandle).toBe(freshHandle);
    expect(driver.start).toHaveBeenCalledTimes(2);
    await host.teardown();
  });
  it('is inert until first demand, shares the handle, and stops on last release', async () => {
    const handle = {};
    const driver = { start: vi.fn(async () => handle), stop: vi.fn(async () => {}) };
    const host = new PresentationResourceHost<object>('session');
    host.configure('audio-fft', { available: true, selected: true, driver });
    expect(driver.start).not.toHaveBeenCalled();
    const first = host.acquire('audio-fft', 'first');
    const shared = host.acquire('audio-fft', 'shared');
    await settle();
    expect(driver.start).toHaveBeenCalledTimes(1);
    expect(host.snapshot('audio-fft').activeHandle).toBe(handle);
    host.release(first);
    expect(driver.stop).not.toHaveBeenCalled();
    host.release(shared);
    await settle();
    expect(driver.stop).toHaveBeenCalledWith(handle);
  });
  it('publishes rejected stops and reclaims completed bindings', async () => {
    const host = new PresentationResourceHost<object>('session');
    let id = 0;
    const driver = { start: vi.fn(async () => ({ id: ++id })), stop: vi.fn(async (handle: { id: number }) => { if (handle.id === 1) throw new Error('stop failed'); }) };
    const health: string[] = [];
    host.subscribe((_resource, state) => { health.push(state.health); });
    host.configure('audio-fft', { available: true, selected: true, driver });
    for (let cycle = 0; cycle < 3; cycle++) {
      const lease = host.acquire('audio-fft', String(cycle));
      await settle();
      host.release(lease);
      await settle();
      expect.soft(health.at(-1)).toBe(host.snapshot('audio-fft').health);
    }
    expect.soft(driver.stop.mock.calls.map(([handle]) => handle.id)).toEqual([1, 2, 3]);
    expect.soft((host as unknown as { bindings: object[] }).bindings).toHaveLength(0);
  });
  it('disposes only a late abandoned handle and survives A→B→A completions', async () => {
    const startA = deferred<object>(), startB = deferred<object>(), startFinal = deferred<object>();
    const stopB = deferred<void>();
    const driver = {
      start: vi.fn().mockImplementationOnce(() => startA.promise)
        .mockImplementationOnce(() => startB.promise).mockImplementationOnce(() => startFinal.promise),
      stop: vi.fn((handle: { id?: string }) => handle.id === 'B' ? stopB.promise : Promise.resolve()),
      dispose: vi.fn(async () => {}),
    };
    const host = new PresentationResourceHost<object>('session');
    const listener = vi.fn();
    host.subscribe(listener);
    host.configure('hardware-scope', { available: true, selected: true, driver });
    const leaseA = host.acquire('hardware-scope', 'A');
    host.release(leaseA);
    const leaseB = host.acquire('hardware-scope', 'B');
    const a = { id: 'stale-A' }, b = { id: 'B' }, currentA = { id: 'current-A' };
    startB.resolve(b); await settle();
    startA.resolve(a); await settle();
    expect(driver.dispose).toHaveBeenCalledWith(a);
    host.release(leaseB);
    host.acquire('hardware-scope', 'A-again');
    startFinal.resolve(currentA); await settle();
    stopB.resolve(); await settle();
    expect(host.snapshot('hardware-scope').activeHandle).toBe(currentA);
    expect(driver.stop).toHaveBeenCalledWith(b);
    const publications = listener.mock.calls.length;
    await host.teardown(); await host.teardown();
    expect(() => host.acquire('hardware-scope', 'late')).toThrow('torn down');
    expect(listener).toHaveBeenCalledTimes(publications);
    expect(driver.stop).toHaveBeenCalledWith(currentA);
    expect(driver.stop).toHaveBeenCalledTimes(2);
  });
  it('keeps unavailable and failed selections honest and requires retry', async () => {
    const handle = {};
    const driver = { start: vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue(handle), stop: vi.fn(async () => {}) };
    const host = new PresentationResourceHost<object>('session');
    host.configure('rx-audio', { available: false, selected: true, driver });
    host.acquire('rx-audio', 'panel');
    expect(driver.start).not.toHaveBeenCalled();
    host.configure('rx-audio', { available: true, selected: true, driver });
    await settle();
    expect(host.snapshot('rx-audio')).toMatchObject({ selected: true, health: 'failed' });
    expect(driver.start).toHaveBeenCalledTimes(1);
    host.retry('rx-audio');
    await settle();
    expect(driver.start).toHaveBeenCalledTimes(2);
  });
});
// ── Tests ──

describe('FrontendRuntime.bootstrap()', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    controller.remote = false;
    controller.active = true;
    controller.prepare.mockResolvedValue(undefined);
    controller.waitForPrimary.mockResolvedValue(undefined);
    controller.assertHostAction.mockImplementation(() => {});
    configureAcceptedCapabilities();
    localStorage.clear();
  });

  it('does not issue an audio routing command for empty storage during bootstrap', async () => {
    const rt = await freshRuntime();
    const cleanup = await rt.bootstrap();
    expect(audioManager.setAudioConfig).not.toHaveBeenCalled();
    await cleanup();
  });

  it('does not replay routing commands on accepted provider changes', async () => {
    localStorage.setItem('icom.audio.main_gain_db', '-27');
    localStorage.setItem('icom.audio.focus', 'main');
    let listener!: Parameters<typeof subscribeCapabilities>[0];
    vi.mocked(subscribeCapabilities).mockImplementation((next) => {
      listener = next;
      next(null);
      return vi.fn();
    });
    const rt = await freshRuntime();
    const cleanup = await rt.bootstrap();
    vi.mocked(audioManager.setAudioConfig).mockClear();
    for (const model of ['IC-7610', 'IC-705', 'IC-7610'] as const) {
      const caps = validateCapabilities(structuredClone(stateWireGoldens[model].capabilities));
      vi.mocked(getCapabilities).mockReturnValue(caps);
      listener(caps);
    }
    expect(audioManager.setAudioConfig).not.toHaveBeenCalled();
    expect(localStorage.getItem('icom.audio.main_gain_db')).toBe('-27');
    expect(localStorage.getItem('icom.audio.focus')).toBe('main');
    localStorage.clear();
    await cleanup();
  });

  it('persists explicit SUB activation without replaying bootstrap config on capability republication', async () => {
    localStorage.setItem('icom.audio.focus', 'main');
    const wire = structuredClone(stateWireGoldens['IC-7610'].capabilities);
    const caps = validateCapabilities({
      ...wire, capabilities: [...wire.capabilities, 'dual_rx', 'lan_dual_rx_audio_routing'],
    });
    const state = structuredClone(stateWireGoldens['IC-7610'].allObserved.data) as unknown as ServerState;
    vi.mocked(getRadioState).mockReturnValue(state);
    vi.mocked(capabilitiesMatchGeneration).mockImplementation((generation) => generation === caps.providerGeneration);
    vi.mocked(getCapabilities).mockReturnValue(caps);
    let listener!: Parameters<typeof subscribeCapabilities>[0];
    vi.mocked(subscribeCapabilities).mockImplementation((next) => {
      listener = next;
      next(caps);
      return vi.fn();
    });
    const rt = await freshRuntime();
    const cleanup = await rt.bootstrap();
    expect(audioManager.setAudioConfig).toHaveBeenLastCalledWith({ focus: 'main' });
    makeVfoHandlers().onSubVfoClick();
    expect(dispatchRadioIntent).toHaveBeenLastCalledWith({ name: 'set_vfo', params: { vfo: 'SUB' } });
    expect(audioManager.setAudioConfig).toHaveBeenLastCalledWith({ focus: 'sub' });
    expect(localStorage.getItem('icom.audio.focus')).toBe('sub');
    vi.mocked(audioManager.setAudioConfig).mockClear();

    vi.mocked(getCapabilities).mockReturnValue(null);
    listener(null);
    vi.mocked(getCapabilities).mockReturnValue(caps);
    listener(caps);
    expect(audioManager.setAudioConfig).not.toHaveBeenCalled();
    expect(localStorage.getItem('icom.audio.focus')).toBe('sub');

    vi.mocked(getRadioState).mockReturnValue(null);
    vi.mocked(capabilitiesMatchGeneration).mockReturnValue(false);
    await cleanup();
  });

  it('acquires before control and waits for primary before audio routing restore', async () => {
    controller.remote = true;
    controller.active = false;
    const acquisition = deferred<void>(), primary = deferred<void>();
    controller.prepare.mockReturnValueOnce(acquisition.promise);
    controller.waitForPrimary.mockReturnValueOnce(primary.promise);
    const rt = await freshRuntime();
    const pending = rt.bootstrap();
    await vi.waitFor(() => expect(controller.prepare).toHaveBeenCalledOnce());
    expect(connect).not.toHaveBeenCalled();
    const binding = vi.mocked(audioManager.setControllerBinding).mock.calls.at(-1)![0]!;
    expect(binding.remote()).toBe(true);
    expect(binding.ready()).toBe(false);
    expect(binding.current(controller.epoch)).toBe(false);
    acquisition.resolve();
    await vi.waitFor(() => expect(connect).toHaveBeenCalledOnce());
    expect(audioManager.setControllerBinding).toHaveBeenCalledWith(expect.objectContaining({
      protocols: expect.any(Function), current: expect.any(Function),
    }));
    let completed = false;
    void pending.then(() => { completed = true; });
    await settle();
    expect(completed).toBe(false);
    controller.active = true;
    primary.resolve();
    const cleanup = await pending;
    expect(rt.remoteController).toBe(true);
    await cleanup();
  });

  it('hurries a pending audio retry on each return of the control channel, until cleanup', async () => {
    const stop = vi.fn();
    vi.mocked(onControlSessionTransition).mockReturnValueOnce(stop);
    const rt = await freshRuntime();
    const cleanup = await rt.bootstrap();
    const transition = vi.mocked(onControlSessionTransition).mock.calls.at(-1)![0];
    transition({ state: 'disconnected', epoch: 1 });
    expect(audioManager.notifyControlConnected).not.toHaveBeenCalled();
    transition({ state: 'connected', epoch: 2 });
    expect(audioManager.notifyControlConnected).toHaveBeenCalledOnce();
    await cleanup();
    expect(stop).toHaveBeenCalledOnce();
  });

  it('a failed bootstrap leaves no control subscription behind', async () => {
    const stop = vi.fn();
    vi.mocked(onControlSessionTransition).mockReturnValueOnce(stop);
    controller.waitForPrimary.mockRejectedValueOnce(new Error('no primary'));
    const rt = await freshRuntime();
    await expect(rt.bootstrap()).rejects.toThrow('no primary');
    expect(stop).toHaveBeenCalledOnce();
  });

  it('refuses busy acquisition before any control or microphone activity and permits deliberate retry', async () => {
    controller.remote = true;
    controller.prepare.mockRejectedValueOnce(new Error('controller busy'));
    const rt = await freshRuntime();
    await expect(rt.bootstrap()).rejects.toThrow('controller busy');
    expect(connect).not.toHaveBeenCalled();
    expect(audioManager.startTx).not.toHaveBeenCalled();
    const cleanup = await rt.bootstrap();
    expect(connect).toHaveBeenCalledOnce();
    await cleanup();
  });

  it('tears down audio immediately on remote loss and detaches the loss listener on cleanup', async () => {
    controller.remote = true;
    const stop = vi.fn();
    controller.onLoss.mockReturnValueOnce(stop);
    const rt = await freshRuntime();
    const cleanup = await rt.bootstrap();
    const lost = controller.onLoss.mock.calls.at(-1)![0];
    lost();
    expect(audioManager.destroy).toHaveBeenCalled();
    // MOR-3753 B: remote loss is automatic teardown — the reason must reach
    // the audio destroy so a latched failure survives it.
    expect(audioManager.destroy).toHaveBeenCalledWith({ automatic: true });
    await cleanup();
    await cleanup();
    expect(stop).toHaveBeenCalledOnce();
  });

  it('stops TX audio silently on local loss without the disconnect teardown', async () => {
    controller.remote = false;
    const rt = await freshRuntime();
    const cleanup = await rt.bootstrap();
    controller.onLoss.mock.calls.at(-1)![0]();
    // Silent recovery: TX audio stops, but no full disconnect teardown and
    // no error toast — wiring the remote-loss UI into the local branch
    // fails every assertion below.
    expect(audioManager.stopTx).toHaveBeenCalledOnce();
    // MOR-3753 B: the local-loss stop is automatic — it must preserve a
    // latched TX failure instead of acknowledging it.
    expect(audioManager.stopTx).toHaveBeenCalledWith({ automatic: true });
    expect(audioManager.destroy).not.toHaveBeenCalled();
    expect(disconnectAll).not.toHaveBeenCalled();
    expect(emitLocalNotification).not.toHaveBeenCalled();
    await cleanup();
  });

  it('rejects remote power actions before any host HTTP submission', async () => {
    const failure = new Error('host action denied');
    controller.assertHostAction.mockImplementation(() => { throw failure; });
    const fetcher = vi.fn();
    vi.stubGlobal('fetch', fetcher);
    try {
      const rt = await freshRuntime();
      await expect(rt.system.powerOn()).rejects.toBe(failure);
      await expect(rt.system.powerOff()).rejects.toBe(failure);
      expect(fetcher).not.toHaveBeenCalled();
    } finally { vi.unstubAllGlobals(); }
  });

  it('stops capture on loss while retaining an unfinished release barrier through cleanup', async () => {
    controller.remote = true;
    const gate = deferred<void>();
    const rt = await freshRuntime();
    const unregister = rt.system.registerPreDisconnectBarrier(() => gate.promise);
    const teardown = vi.spyOn(presentationResources, 'teardown').mockResolvedValue();
    try {
      const cleanup = await rt.bootstrap();
      controller.onLoss.mock.calls.at(-1)![0]();
      expect(audioManager.destroy).toHaveBeenCalled();
      let completed = false;
      const pending = cleanup().then(() => { completed = true; });
      await settle();
      expect(completed).toBe(false);
      expect(controller.release).not.toHaveBeenCalled();
      gate.resolve();
      await pending;
      expect(controller.release).toHaveBeenCalledOnce();
      expect(teardown).toHaveBeenCalledOnce();
    } finally { unregister(); teardown.mockRestore(); }
  });

  it('defers a remount acquisition until the previous controller release settles', async () => {
    controller.remote = true;
    const rt = await freshRuntime();
    const gate = deferred<void>();
    const unregister = rt.system.registerPreDisconnectBarrier(() => gate.promise);
    const first = await rt.bootstrap();
    const prepares = controller.prepare.mock.calls.length;
    const ending = first();
    const next = rt.bootstrap();
    try {
      await settle();
      expect(controller.prepare).toHaveBeenCalledTimes(prepares);
      expect(connect).toHaveBeenCalledOnce();
      gate.resolve();
      await ending;
      await next;
      expect(connect).toHaveBeenCalledTimes(2);
    } finally {
      gate.resolve();
      unregister();
      await ending;
      const second = await next;
      await second();
    }
  });

  it('waits for accepted capability-store generations before configuring resources', async () => {
    const teardown = vi.spyOn(presentationResources, 'teardown')
      .mockImplementation(async () => {});
    const capabilityUnsubscribe = vi.fn();
    (subscribeCapabilities as ReturnType<typeof vi.fn>).mockImplementation((listener) => {
      listener(null);
      return capabilityUnsubscribe;
    });
    const rt = await freshRuntime();

    const cleanup = await rt.bootstrap();

    expect(fetchCapabilities).not.toHaveBeenCalled();
    expect(setCapabilities).not.toHaveBeenCalled();
    expect(presentationResources.snapshot('hardware-scope')).toMatchObject({
      available: false, selected: false, demand: 0,
    });
    expect(presentationResources.snapshot('audio-fft')).toMatchObject({
      available: false, selected: false, demand: 0,
    });
    expect(presentationResources.snapshot('rx-audio')).toMatchObject({
      available: false, demand: 0,
    });

    const listener = (subscribeCapabilities as ReturnType<typeof vi.fn>).mock.calls.at(-1)?.[0];
    expect(listener).toEqual(expect.any(Function));
    listener({
      ...fakeCaps,
      stateContractVersion: 1,
      providerGeneration: 7,
      scope: true,
      capabilities: ['audio', 'scope'],
      scopeSource: 'hardware',
    });
    expect(presentationResources.snapshot('hardware-scope')).toMatchObject({
      available: true, selected: true, demand: 0,
    });
    expect(presentationResources.snapshot('audio-fft')).toMatchObject({
      available: true, selected: true, demand: 0,
    });
    expect(presentationResources.snapshot('rx-audio')).toMatchObject({
      available: true, demand: 0,
    });
    expect(audioManager.startRx).not.toHaveBeenCalled();
    expect(getChannel).not.toHaveBeenCalled();

    listener(null);
    expect(presentationResources.snapshot('hardware-scope').available).toBe(false);
    expect(presentationResources.snapshot('audio-fft').available).toBe(false);
    expect(presentationResources.snapshot('rx-audio').available).toBe(false);
    expect(audioManager.startRx).not.toHaveBeenCalled();
    expect(getChannel).not.toHaveBeenCalled();

    await cleanup();
    expect(capabilityUnsubscribe).toHaveBeenCalledTimes(1);
    teardown.mockRestore();
  });

  it('runs the full bootstrap sequence on the first call', async () => {
    const rt = await freshRuntime();

    const cleanup = await rt.bootstrap();

    // 1. Accepted capability-store listener registered; no HTTP capability writer.
    expect(subscribeCapabilities).toHaveBeenCalledTimes(1);
    expect(fetchCapabilities).not.toHaveBeenCalled();
    expect(clearLegacyPendingModInputRestore).toHaveBeenCalledTimes(1);
    expect(setCapabilities).not.toHaveBeenCalled();

    // 4. WebSocket connected
    expect(connect).toHaveBeenCalledWith('/api/v1/ws');

    // 5. subscribe message sent
    expect(sendRaw).toHaveBeenCalledWith({ type: 'subscribe', streams: ['events'] });

    // returns a callable cleanup
    expect(typeof cleanup).toBe('function');
  });

  it('is idempotent — second call is a no-op and returns the same cleanup', async () => {
    const rt = await freshRuntime();

    const cleanup1 = await rt.bootstrap();
    const cleanup2 = await rt.bootstrap();

    // Transport functions only invoked once total
    expect(subscribeCapabilities).toHaveBeenCalledTimes(1);
    expect(connect).toHaveBeenCalledTimes(1);
    expect(sendRaw).toHaveBeenCalledTimes(1);

    // Both calls return the same handle
    expect(cleanup1).toBe(cleanup2);
  });

  it('cleanup function tears down presentation resources (no polling to stop, MOR-1409 A09b)', async () => {
    const order: string[] = [];
    const teardown = vi.spyOn(presentationResources, 'teardown')
      .mockImplementation(async () => { order.push('resources'); });
    const rt = await freshRuntime();
    const cleanup = await rt.bootstrap();
    await cleanup();
    await cleanup();
    expect(teardown).toHaveBeenCalledTimes(1);
    expect(order).toEqual(['resources']);
    teardown.mockRestore();
  });

  // MOR-1060 — the App remount seam. A second App instance must get a live
  // runtime, not the cached cleanup of an instance that already tore down.
  it('re-bootstraps after cleanup so a remounted App gets a live runtime', async () => {
    const teardown = vi.spyOn(presentationResources, 'teardown')
      .mockImplementation(async () => {});
    const rt = await freshRuntime();
    const internals = rt as unknown as { _ended: boolean };

    const cleanup = await rt.bootstrap();
    await cleanup();
    expect(internals._ended).toBe(true);

    const second = await rt.bootstrap();

    expect(subscribeCapabilities).toHaveBeenCalledTimes(2);
    expect(connect).toHaveBeenCalledTimes(2);
    expect(sendRaw).toHaveBeenCalledTimes(2);
    expect(second).not.toBe(cleanup);
    // The facades are re-armed, not latched closed by the previous teardown.
    expect(internals._ended).toBe(false);
    const lease = rt.acquireHardwareScope('remount-probe');
    presentationResources.release(lease);

    // MUTATION KILLED: clearing the cache from a cleanup body that can run
    // more than once. Re-invoking the first instance's cleanup must stay a
    // no-op and must not drop the SECOND instance's registration — otherwise
    // a third bootstrap silently re-runs the transport chain on a live
    // runtime.
    await cleanup();
    expect(subscribeCapabilities).toHaveBeenCalledTimes(2);
    expect(await rt.bootstrap()).toBe(second);

    await second();
    teardown.mockRestore();
  });

  it('propagates capability-listener setup error and allows retry', async () => {
    const rt = await freshRuntime();
    const error = new Error('network failure');
    (subscribeCapabilities as ReturnType<typeof vi.fn>).mockImplementationOnce(() => {
      throw error;
    });

    await expect(rt.bootstrap()).rejects.toThrow('network failure');

    // connect and sendRaw must NOT have been called
    expect(connect).not.toHaveBeenCalled();
    expect(sendRaw).not.toHaveBeenCalled();

    // Runtime is not latched — retry should work
    configureAcceptedCapabilities();
    const cleanup = await rt.bootstrap();
    expect(typeof cleanup).toBe('function');
    expect(subscribeCapabilities).toHaveBeenCalledTimes(2);
  });

  // MOR-1409 A13b (correction 5246842617 §5): the inert no-op stub is
  // deleted in the same head that removes `send()`'s last two production
  // callers (RadioLayout.svelte's scope-dual/scope-receiver toggles) — no
  // separate post-A13 micro-slice is needed for either deletion.
  it('no longer exposes setPollingMultiplier (MOR-1409 A13b — the inert A09b stub is deleted)', async () => {
    const rt = await freshRuntime();
    const surface = rt as unknown as Record<string, unknown>;

    expect(surface.setPollingMultiplier).toBeUndefined();
  });

  it('serializes concurrent callers — both share single in-flight bootstrap', async () => {
    const rt = await freshRuntime();

    // Invoke bootstrap concurrently (not sequentially)
    const [cleanup1, cleanup2] = await Promise.all([rt.bootstrap(), rt.bootstrap()]);

    // Each transport function called exactly once, not twice
    expect(subscribeCapabilities).toHaveBeenCalledTimes(1);
    expect(connect).toHaveBeenCalledTimes(1);
    expect(sendRaw).toHaveBeenCalledTimes(1);

    // Both callers get the same cleanup function
    expect(cleanup1).toBe(cleanup2);
  });
});

describe('FrontendRuntime command dispatch and state-hatch removal (MOR-1409 A08)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    configureAcceptedCapabilities();
  });

  // MOR-1409 A13b (correction 5246842617 §5): `send()` is deleted in the
  // same head that migrates its last two production callers
  // (RadioLayout.svelte's scope-dual/scope-receiver toggles) to
  // `bindSemanticSurfaceHandlers().scopeControls`. Same surface-absence
  // idiom as the `patchActiveReceiver`/`patchState` pin below (A08).
  it('no longer exposes send() (MOR-1409 A13b — the typed-facade delegator is deleted)', async () => {
    const rt = await freshRuntime();
    const surface = rt as unknown as Record<string, unknown>;

    expect(surface.send).toBeUndefined();
  });

  it('no longer exposes the patchActiveReceiver/patchState escape hatches', async () => {
    const rt = await freshRuntime();
    const surface = rt as unknown as Record<string, unknown>;

    expect(surface.patchActiveReceiver).toBeUndefined();
    expect(surface.patchState).toBeUndefined();
  });
});

describe('FrontendRuntime operator-notifier wiring (MOR-1783)', () => {
  it('injects a sink that forwards TX-audio error banners to the transport bus', () => {
    expect(injectedOperatorNotifier).toEqual(expect.any(Function));
    injectedOperatorNotifier?.('error', 'TX audio failed', 'txAudioStopped');
    expect(emitLocalNotification).toHaveBeenCalledWith('error', 'TX audio failed', 'txAudioStopped');
  });
});

describe('FrontendRuntime hardware scope and DX facades', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    configureAcceptedCapabilities();
  });

  it('shares one filtered control subscription and unsubscribes exactly', async () => {
    let controlHandler: ((message: unknown) => void) | undefined;
    const controlUnsubscribe = vi.fn();
    (onMessage as ReturnType<typeof vi.fn>).mockImplementation((handler) => {
      controlHandler = handler;
      return controlUnsubscribe;
    });
    const rt = await freshRuntime();
    const first = vi.fn();
    const second = vi.fn();
    const unsubscribeFirst = rt.subscribeDx(first);
    const unsubscribeSecond = rt.subscribeDx(second);

    expect(onMessage).toHaveBeenCalledTimes(1);
    controlHandler?.({ type: 'state', data: {} });
    controlHandler?.({ type: 'dx_spot', spot: { call: 'K1ABC' } });
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);

    unsubscribeFirst();
    unsubscribeFirst();
    controlHandler?.({ type: 'dx_spots', spots: [] });
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(2);
    expect(controlUnsubscribe).not.toHaveBeenCalled();
    unsubscribeSecond();
    expect(controlUnsubscribe).toHaveBeenCalledTimes(1);
  });
});

describe('FrontendRuntime canonical default scope status', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    configureAcceptedCapabilities();
  });
  it('keeps capability-denied hardware inert', async () => {
    const rt = await freshRuntime();
    await rt.bootstrap();
    expect(presentationResources.snapshot('hardware-scope')).toMatchObject({
      available: false, selected: false, demand: 0, health: 'inactive',
    });
  });
  it('keeps both sources eligible while summarizing only the hardware default', async () => {
    const hardware = makeScopeChannel(), audio = makeScopeChannel();
    (getChannel as ReturnType<typeof vi.fn>).mockImplementation(
      (name) => name === 'scope' ? hardware : audio,
    );
    configureAcceptedCapabilities({
      ...fakeCaps, capabilities: ['audio', 'scope'], scopeSource: 'hardware',
    });
    const rt = await freshRuntime();
    await rt.bootstrap();
    expect(presentationResources.snapshot('hardware-scope')).toMatchObject({
      available: true, selected: true, demand: 0,
    });
    expect(presentationResources.snapshot('audio-fft')).toMatchObject({
      available: true, selected: true, demand: 0,
    });
    expect(rt.defaultScopeStatus).toEqual({
      source: 'hardware', available: true, resourceSelected: true, demand: 0,
      lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
    });
    presentationResources.configure('hardware-scope', { available: false, selected: true });
    expect(rt.defaultScopeStatus).toMatchObject({ source: 'hardware', available: false, resourceSelected: true });
    presentationResources.configure('hardware-scope', { available: true, selected: true });
    const hardwareLease = rt.acquireHardwareScope('viewer');
    const hardwareShared = rt.acquireHardwareScope('shared');
    const audioLease = presentationResources.acquire('audio-fft', 'supplemental');
    expect(rt.defaultScopeStatus).toMatchObject({
      source: 'hardware', demand: 2, lifecycle: 'starting',
      transport: 'disconnected', frameSeen: false,
    });
    await settle();
    expect(presentationResources.snapshot('audio-fft')).toMatchObject({
      selected: true, demand: 1, health: 'streaming',
    });
    expect(rt.defaultScopeStatus.lifecycle).toBe('streaming');
    for (const state of ['connecting', 'connected', 'reconnecting', 'disconnected'] as const) {
      hardware.setState(state);
      expect(rt.defaultScopeStatus.transport).toBe(state);
      expect(rt.defaultScopeStatus.frameSeen).toBe(false);
    }
    hardware.setState('connected');
    hardware.frame();
    expect(rt.defaultScopeStatus.frameSeen).toBe(true);
    hardware.setState('reconnecting');
    hardware.setState('connected');
    expect(rt.defaultScopeStatus.frameSeen).toBe(false);
    rt.releaseHardwareScope(hardwareLease);
    expect(rt.defaultScopeStatus.demand).toBe(1);
    expect(hardware.disconnect).not.toHaveBeenCalled();
    rt.releaseHardwareScope(hardwareShared);
    presentationResources.release(audioLease);
    await settle();
    expect(hardware.disconnect).toHaveBeenCalledTimes(1);
  });
  it('publishes the audio default and inert facts without fallback', async () => {
    (getChannel as ReturnType<typeof vi.fn>).mockReturnValue(makeScopeChannel());
    configureAcceptedCapabilities({
      ...fakeCaps, scope: true, capabilities: ['audio', 'scope'], scopeSource: 'audio_fft',
    });
    const rt = await freshRuntime();
    await rt.bootstrap();
    expect(rt.defaultScopeStatus).toEqual({
      source: 'audio_fft', available: true, resourceSelected: true, demand: 0,
      lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
    });
    expect(presentationResources.snapshot('hardware-scope')).toMatchObject({ available: true, selected: true, demand: 0 });
    expect(getChannel).not.toHaveBeenCalled();
    (getChannel as ReturnType<typeof vi.fn>).mockImplementationOnce(() => {
      throw new Error('offline');
    });
    const failedLease = presentationResources.acquire('audio-fft', 'failed');
    await settle();
    expect(rt.defaultScopeStatus.lifecycle).toBe('failed');
    presentationResources.release(failedLease);
    configureAcceptedCapabilities({
      ...fakeCaps, scope: true, capabilities: ['audio', 'scope'], scopeSource: 'invalid',
      audioFftAvailable: false,
    });
    const invalid = await freshRuntime();
    await invalid.bootstrap();
    expect(invalid.defaultScopeStatus).toEqual({
      source: null, available: false, resourceSelected: false, demand: 0,
      lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
    });
    expect(presentationResources.snapshot('hardware-scope')).toMatchObject({
      available: true, selected: true, demand: 0,
    });
    expect(presentationResources.snapshot('audio-fft')).toMatchObject({
      available: false, selected: false, demand: 0,
    });
    expect(getChannel).toHaveBeenCalledExactlyOnceWith('scope');
  });
  it('shares, coalesces, and exactly tears down the reactive bridge', async () => {
    const hardware = makeScopeChannel();
    (getChannel as ReturnType<typeof vi.fn>).mockReturnValue(hardware);
    configureAcceptedCapabilities({
      ...fakeCaps, capabilities: ['audio', 'scope'], scopeSource: 'hardware',
    });
    const rt = await freshRuntime();
    const hostListeners = (presentationResources as any).listeners as Set<unknown>;
    const healthListeners = (scopeController as any)._healthSubscribers as Map<unknown, unknown>;
    let reads = 0;
    const observe = () => effect_root(() => {
      render_effect(() => { rt.defaultScopeStatus; reads += 1; });
    });
    expect(rt.defaultScopeStatus.demand).toBe(0);
    expect([hostListeners.size, healthListeners.size]).toEqual([0, 0]);
    const stopFirst = observe(), stopShared = observe();
    expect([hostListeners.size, healthListeners.size]).toEqual([1, 1]);
    (subscribeCapabilities as ReturnType<typeof vi.fn>).mockImplementationOnce(() => {
      throw new Error('offline');
    });
    await expect(rt.bootstrap()).rejects.toThrow('offline');
    expect([hostListeners.size, healthListeners.size]).toEqual([1, 1]);
    configureAcceptedCapabilities({
      ...fakeCaps, capabilities: ['audio', 'scope'], scopeSource: 'hardware',
    });
    await rt.bootstrap();
    const lease = rt.acquireHardwareScope('viewer');
    await settle();
    const before = reads;
    hardware.setState('connecting');
    hardware.setState('connected');
    flushSync();
    expect(reads).toBe(before + 2);
    expect(rt.defaultScopeStatus).toMatchObject({
      demand: 1, lifecycle: 'streaming', transport: 'connected', frameSeen: false,
    });
    stopFirst(); await settle();
    expect([hostListeners.size, healthListeners.size]).toEqual([1, 1]);
    stopShared(); await settle();
    expect([hostListeners.size, healthListeners.size]).toEqual([0, 0]);
    const stopRemount = observe();
    expect([hostListeners.size, healthListeners.size]).toEqual([1, 1]);
    rt.releaseHardwareScope(lease);
    stopRemount(); await settle();
    expect([hostListeners.size, healthListeners.size]).toEqual([0, 0]);
  });
});
describe('FrontendRuntime RX LIVE intent', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    configureAcceptedCapabilities();
    presentationResources.retry('rx-audio');
  });

  it('keeps panel commands behind the runtime authority', () => {
    const source = readFileSync('src/lib/runtime/commands/panel-commands.ts', 'utf8');
    expect(source).not.toMatch(/audioManager\.(startRx|stopRx)\(/);
  });

  it('shares one LIVE lease and ignores duplicate and late exits', async () => {
    const rt = await freshRuntime();
    await rt.bootstrap();
    const panelA = makeRxAudioHandlers();
    const panelB = makeRxAudioHandlers();

    panelA.onMonitorModeChange('live');
    panelA.onMonitorModeChange('live');
    panelB.onMonitorModeChange('live');
    await settle();

    expect(audioManager.startRx).toHaveBeenCalledTimes(1);
    expect(presentationResources.snapshot('rx-audio')).toMatchObject({
      demand: 1,
      health: 'streaming',
      activeHandle: audioManager,
    });

    panelB.onMonitorModeChange('radio');
    panelB.onMonitorModeChange('radio');
    panelA.onMonitorModeChange('radio');
    await settle();
    await new Promise((resolve) => setTimeout(resolve, 10));

    expect(audioManager.stopRx).toHaveBeenCalledTimes(1);
    expect(presentationResources.snapshot('rx-audio').demand).toBe(0);

    panelA.onMonitorModeChange('mute');
    await settle();
    expect(presentationResources.snapshot('rx-audio').demand).toBe(0);
    expect(audioManager.startRx).toHaveBeenCalledTimes(1);
    expect(audioManager.stopRx).toHaveBeenCalledTimes(1);
  });

  it('does not start while unavailable or implicitly retry a rejected start', async () => {
    const unavailable = await freshRuntime();
    configureAcceptedCapabilities({
      ...fakeCaps,
      audio: false,
      capabilities: [],
    });
    await unavailable.bootstrap();
    unavailable.setRxLive(true);
    await settle();
    expect(audioManager.startRx).not.toHaveBeenCalled();
    unavailable.setRxLive(false);

    const failed = await freshRuntime();
    configureAcceptedCapabilities();
    await failed.bootstrap();
    (audioManager.startRx as ReturnType<typeof vi.fn>).mockImplementationOnce(() => {
      throw new Error('offline');
    });
    failed.setRxLive(true);
    await settle();
    failed.setRxLive(true);
    await settle();

    expect(audioManager.startRx).toHaveBeenCalledTimes(1);
    expect(presentationResources.snapshot('rx-audio')).toMatchObject({
      demand: 1,
      health: 'failed',
      activeHandle: undefined,
    });
    failed.setRxLive(false);
  });

  it('tears down once, in order, and never restarts after final cleanup', async () => {
    const channel = {
      state: 'disconnected',
      connect: vi.fn(),
      disconnect: vi.fn(),
      sessionEpoch: 1, sendRaw: vi.fn(() => true), onMessage: () => () => {},
      onBinary: vi.fn(() => vi.fn()),
      onStateChange: vi.fn(() => vi.fn()),
    };
    (getChannel as ReturnType<typeof vi.fn>).mockReturnValue(channel);
    configureAcceptedCapabilities({
      ...fakeCaps,
      scope: true,
      capabilities: ['audio', 'scope'],
      scopeSource: 'hardware',
    });
    const unsubscribeDx = vi.fn();
    (onMessage as ReturnType<typeof vi.fn>).mockReturnValue(unsubscribeDx);
    const rt = await freshRuntime();
    await rt.bootstrap();
    const hostListeners = (presentationResources as any).listeners as Set<unknown>;
    const healthListeners = (scopeController as any)._healthSubscribers as Map<unknown, unknown>;
    const stopStatus = effect_root(() => {
      render_effect(() => { rt.defaultScopeStatus; });
    });
    expect([hostListeners.size, healthListeners.size]).toEqual([1, 1]);
    rt.setRxLive(true);
    const hardwareLease = rt.acquireHardwareScope('SpectrumPanel');
    rt.subscribeDx(vi.fn());
    await settle();

    const cleanup = await rt.bootstrap();
    await cleanup();
    await cleanup();
    rt.setRxLive(true);
    await settle();
    await new Promise((resolve) => setTimeout(resolve, 10));

    expect(audioManager.startRx).toHaveBeenCalledTimes(1);
    expect(audioManager.stopRx).toHaveBeenCalledTimes(1);
    expect(channel.disconnect).toHaveBeenCalledTimes(1);
    expect(unsubscribeDx).toHaveBeenCalledTimes(1);
    expect([hostListeners.size, healthListeners.size]).toEqual([0, 0]);
    expect(rt.releaseHardwareScope(hardwareLease)).toBe(false);
    expect(() => rt.acquireHardwareScope('late')).toThrow('torn down');
    expect(() => rt.subscribeDx(vi.fn())).toThrow('torn down');
    expect(presentationResources.snapshot('rx-audio')).toMatchObject({
      demand: 0,
      health: 'inactive',
      activeHandle: undefined,
    });
    stopStatus(); await settle();
    const stopAfterFinal = effect_root(() => {
      render_effect(() => { rt.defaultScopeStatus; });
    });
    expect([hostListeners.size, healthListeners.size]).toEqual([0, 0]);
    stopAfterFinal(); await settle();
  });
});

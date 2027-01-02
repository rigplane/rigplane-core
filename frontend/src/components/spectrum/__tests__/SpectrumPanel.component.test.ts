import { webglFixture } from '$lib/renderers/__tests__/webgl-fixture';
import { RecordedPath, recordCanvasLayers } from '$lib/renderers/__tests__/canvas-layers-fixture';
/**
 * SpectrumPanel component-level render tests.
 * Mounts the actual Svelte component in jsdom and verifies DOM structure,
 * child component slots, and event wiring.
 * MOR-4241 product-seam coverage: semantic-scope-projection.component.test.ts,
 * paired with Python's test_scope_health_watchdog_mor3690.py::
 * test_scope_ctr_control_and_scope_wire_replay using shared wire documents.
 * MOR-4534: every grant fed here is a document the real handler produced —
 * tests/fixtures/scope-control/replies.json, replayed by
 * tests/web/test_scope_reply_fixture.py::test_reply_fixture_is_what_the_real_handler_sends.
 * MOR-4452: the SCROLL-C span-preset frames are the exact /api/v1/scope wire
 * documents the real journey produced from the trimmed hardware wave —
 * tests/fixtures/scope-scroll-c/*.bin, replayed by
 * tests/test_scroll_c_span_preset_wire_mor4452.py::test_trimmed_scroll_c_wave_streams_the_span_preset_window.
 * MOR-5509: IQ capabilities, zoom requests, grants and levels frame share
 * tests/fixtures/scope-iq-replay/zoom-levels.{json,bin}, replayed by
 * tests/web/test_iq_scope_replay_fixture.py::test_iq_zoom_levels_fixture_is_what_the_real_server_sends.
 * MOR-5509: the SDR placement statuses (out of range, retuning, timeout,
 * provider failure over the stuck timeout, fresh-frame recovery) replay
 * tests/fixtures/scope-iq-replay/placement-status.json,
 * recorded through the real WebServer and /api/v1/ws control channel by
 * tests/web/test_iq_scope_replay_fixture.py::test_iq_placement_status_documents_are_what_the_real_server_sends.
 * Malformed grants are parser-rejection cases in scope-wire-v2.test.ts.
 */
import { describe, it, expect, vi, beforeEach, afterEach, type Mock, onTestFinished } from 'vitest';
import { createRawSnippet, mount, unmount, flushSync, type Snippet } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';
import { get } from 'svelte/store';
import * as svelteClient from 'svelte/internal/client';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { scopeWire, audioScopeGoldenNames, loadAudioScopeGolden, loadIqScopeReplay, loadScopeLevelsContract, loadScopeReply, loadScrollCScopeGolden } from '../../../lib/runtime/__tests__/scope-wire-fixture';
import { EMPTY_SCOPE_PASSBAND_DISPLAY, projectScopePassbandDisplay,
  type ScopePassbandDisplay, type ScopePassbandDisplayInput, type ScopePassbandDiagnostics } from '$lib/runtime/adapters/scope-passband-display';
import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
import { ScopeController, type ScopeSpanControl } from '$lib/runtime/scope-controller.svelte';
import type { ScopeStream } from '$lib/runtime/scope-stream';
import { validateCapabilities } from '$lib/types/capabilities';
import type { MoreScreenSnippet } from '../spectrum-toolbar-logic';
import spanCapabilities from '../../../../../tests/fixtures/scope-span-capabilities.json';
import sdrPlacementDocuments from '../../../../../tests/fixtures/scope-iq-replay/placement-status.json';
import { WsChannel } from '$lib/transport/ws-client';
import { controllerClient } from '$lib/transport/controller-client';
import PanadapterDisplay from '../../../skins/segmentline/PanadapterDisplay.svelte';
import { projectPeerSplitDisplay } from '../../../semantic/radio-display-model';
import AudioSpectrumPanel from '../../../components-v2/panels/audio-scope/AudioSpectrumPanel.svelte';
import VfoSurface from '../../../semantic/VfoSurface.svelte';
import ScopeControlsSurface from '../../../semantic/ScopeControlsSurface.svelte';
import { topologyFixtures, withScopeControls } from '../../../semantic/fixtures/topologies';
import {
  audioScopeWindow, scopeSlotKey, toSpectrumAuthority, type ScopeFrame, type SpectrumAuthority, type SpectrumFilterRule } from '$lib/runtime/adapters/scope-adapter';
import stateWireGoldens from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';
import type { FilterWidthDisplay, ScopeControlsViewModel } from '../../../semantic/radio-view-model';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import { ScopeRenderTrace, type TraceReceipt } from '$lib/runtime/scope-render-trace';
import { radio } from '$lib/stores/radio.svelte';
import { setCapabilities, clearCapabilities, hasCapability } from '$lib/stores/capabilities.svelte';
import { requestWaterfallRefStep } from '../waterfall-ref-step';
import enUS from '$lib/i18n/locales/en-US.json';
import jaJP from '$lib/i18n/locales/ja-JP.json';
import ruRU from '$lib/i18n/locales/ru-RU.json';
import { setLocale } from '$lib/i18n';

/** MOR-4534: feeds a grant the real handler produced; it must answer the request this panel sent. */
function feedReply(stream: ScopeStream, name: string): void {
  const reply = loadScopeReply(name);
  expect([reply.sourceId, reply.receiver, reply.requestSeq])
    .toEqual([stream.subscription?.sourceId, stream.subscription?.receiver, stream.subscription?.requestSeq]);
  stream.handleMessage(reply);
}

const panelEffects = vi.hoisted(() => ({ next: 0, runs: new Map<number, number>(), origins: new Map<number, string>() }));
const realUserEffect = svelteClient.user_effect;
vi.spyOn(svelteClient, 'user_effect').mockImplementation((fn: () => void) => {
  const caller = new Error().stack?.split('\n').find((line) => line.includes('.svelte:')) ?? '';
  if (!caller.includes('SpectrumPanel.svelte')) return realUserEffect(fn);
  const id = ++panelEffects.next;
  panelEffects.runs.set(id, 0);
  panelEffects.origins.set(id, caller);
  return realUserEffect(() => {
    panelEffects.runs.set(id, (panelEffects.runs.get(id) ?? 0) + 1);
    return fn();
  });
});

// ---------------------------------------------------------------------------
// Global mocks (must be before component import)
// ---------------------------------------------------------------------------

// Canvas 2D context — noop stub so <canvas> calls don't throw in jsdom
const noop = () => {};
const noopCanvas: Record<string, unknown> = {
  fillRect: noop,
  fillText: vi.fn(),
  quadraticCurveTo: noop,
  clearRect: noop,
  getImageData: (_sx: number, _sy: number, w: number, h: number) => ({
    data: new Uint8ClampedArray(w * h * 4),
    width: w,
    height: h,
  }),
  createImageData: (w: number, h: number) => ({
    data: new Uint8ClampedArray(w * h * 4),
    width: w,
    height: h,
  }),
  putImageData: noop,
  drawImage: noop,
  createLinearGradient: () => ({ addColorStop: noop }),
  createRadialGradient: () => ({ addColorStop: noop }),
  createPattern: () => null,
  beginPath: noop,
  closePath: noop,
  moveTo: noop,
  lineTo: noop,
  arc: noop,
  arcTo: noop,
  rect: noop,
  fill: noop,
  stroke: noop,
  clip: noop,
  save: noop,
  restore: noop,
  scale: noop,
  rotate: noop,
  translate: noop,
  transform: noop,
  setTransform: noop,
  setLineDash: noop,
  measureText: () => ({ width: 0 }),
  canvas: { width: 800, height: 400 },
  fillStyle: '',
  strokeStyle: '',
  lineWidth: 1,
  font: '',
  textAlign: '',
  textBaseline: '',
  globalAlpha: 1,
  globalCompositeOperation: 'source-over',
};

const panelCanvasContext = function (this: HTMLCanvasElement, type: string) {
  if (type === 'webgl2') return webglFixture(this.width, this.height).gl;
  if (type === '2d') return noopCanvas;
  return null;
};
HTMLCanvasElement.prototype.getContext = vi.fn(panelCanvasContext) as any;

// ResizeObserver — MOR-4271: the scope canvases size through a
// CanvasSurface, so the observer must report a real box (asynchronously to
// the observe() call would also do). The 200x100 box matches the pointer
// geometry fixture used by the waterfall tap tests.
// Individual describes override this with their own controllable stub where
// they drive sizes explicitly.
class MockResizeObserver {
  constructor(private readonly callback: ResizeObserverCallback) {}
  observe(target: Element) {
    this.callback([{ target, contentRect: { width: 200, height: 100 } } as ResizeObserverEntry],
      this as unknown as ResizeObserver);
  }
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver = MockResizeObserver as any;

// requestAnimationFrame / cancelAnimationFrame
globalThis.requestAnimationFrame = vi.fn((cb: FrameRequestCallback) => {
  return setTimeout(() => cb(performance.now()), 0) as unknown as number;
});
globalThis.cancelAnimationFrame = vi.fn((id: number) => clearTimeout(id));

// jsdom does not implement `Element.scrollIntoView` at all; MOR-1456's
// `focus_target` dispatch calls it unconditionally after `.focus()`.
Element.prototype.scrollIntoView = vi.fn();
HTMLElement.prototype.setPointerCapture = vi.fn();
HTMLElement.prototype.releasePointerCapture = vi.fn();

// localStorage stub (jsdom may not expose it as a proper Storage)
const storageMap = new Map<string, string>();
Object.defineProperty(globalThis, 'localStorage', {
  value: {
    getItem: vi.fn((key: string) => storageMap.get(key) ?? null),
    setItem: vi.fn((key: string, val: string) => storageMap.set(key, val)),
    removeItem: vi.fn((key: string) => storageMap.delete(key)),
    clear: vi.fn(() => storageMap.clear()),
    get length() { return storageMap.size; },
    key: vi.fn(() => null),
  },
  writable: true,
  configurable: true,
});

// ---------------------------------------------------------------------------
// Module mocks
// ---------------------------------------------------------------------------

type TestScopeFrame = ScopeFrame;
// MOR-4270: the harness mounts the REAL ScopeController against fake
// channels, so every frame assertion runs the real ingress, stream and
// sink path (zero-copy included). The bridge is assigned after imports.
type ScopeBridge = {
  spanControl: ScopeSpanControl | null;
  readonly connectionEpoch: number;
  nextRequestSeq(): number;
  stream(source: 'hardware' | 'audio_fft'): ReturnType<ScopeController['stream']>;
  registerPresentationDriver: ScopeController['registerPresentationDriver'];
  subscribeTraceReceipt: ScopeController['subscribeTraceReceipt'];
  snapshotHealth: ScopeController['snapshotHealth'];
  subscribeHealth: ScopeController['subscribeHealth'];
  readonly hardwareScopeConnected: boolean;
  readonly hardwareScopeFrameLive: boolean;
};

const runtimeHarness = vi.hoisted(() => {
  const state = {
    capturedHardwareFrame: null as ((frame: TestScopeFrame) => void) | null,
    capturedDxMessage: null as ((message: unknown) => void) | null,
    currentState: Object.freeze({ source: 'test-state', providerGeneration: 17, active: 'MAIN' }) as unknown,
    currentCaps: Object.freeze({ source: 'test-capabilities' }) as unknown,
    currentRadioHealth: null as import('$lib/types/state').RadioHealthPublic | null,
    currentSession: { state: 'connected' as const, epoch: 1 },
    mockScopeConnected: true,
    mockScopeFrameLive: true,
    tuningStep: 1_000,
    nextLeaseId: 0,
    hardwareUnsubscribe: vi.fn(),
    dxUnsubscribe: vi.fn(),
    driverBridge: {
      startHardware: (() => Object.freeze({ resource: 'hardware-scope' as const, sessionEpoch: 'test', id: 0 })) as () => unknown,
      stopHardware: (_lease: unknown) => {},
      startAudio: (() => Object.freeze({ resource: 'audio-fft' as const })) as () => unknown,
      stopAudio: (_lease: unknown) => {},
    },
  };
  const runtime = {
    get state() { return state.currentState; },
    get caps() { return state.currentCaps; },
    get controlSession() { return state.currentSession; },
    get radioHealth() { return state.currentRadioHealth; },
    onTxAudioDied: () => () => {},
    defaultScopeStatus: { transport: 'connected' },
    scope: null as unknown as ScopeBridge,
    acquireHardwareScope: vi.fn(() => state.driverBridge.startHardware()),
    releaseHardwareScope: vi.fn((lease: unknown) => state.driverBridge.stopHardware(lease)),
    subscribeDx: vi.fn((handler: (message: unknown) => void) => {
      state.capturedDxMessage = handler;
      return state.dxUnsubscribe;
    }),
    send: vi.fn(),
  };
  return { state, runtime };
});

const runtimeFacts = new SvelteMap<string, unknown>([
  ['caps', runtimeHarness.state.currentCaps], ['state', runtimeHarness.state.currentState],
  ['radioHealth', null],
]);
Object.defineProperty(runtimeHarness.state, 'currentRadioHealth', {
  get: () => runtimeFacts.get('radioHealth') as import('$lib/types/state').RadioHealthPublic | null,
  set: value => runtimeFacts.set('radioHealth', value),
});
Object.defineProperty(runtimeHarness.state, 'currentState', {
  get: () => runtimeFacts.get('state'), set: value => runtimeFacts.set('state', value),
});
Object.defineProperty(runtimeHarness.state, 'currentCaps', {
  get: () => runtimeFacts.get('caps'),
  set: value => {
    runtimeFacts.set('caps', value);
    const caps = value as { scopeSources?: readonly string[]; scopeSource?: string; scopeDefaultSourceId?: 'radio' | 'iq_fft' | 'audio_fft' | null };
    scopeControllerHarness.configureSources(caps.scopeSources ??
      [caps.scopeSource === 'sdr' ? 'iq_fft' : caps.scopeSource === 'audio_fft' ? 'audio_fft' : 'radio'], caps.scopeDefaultSourceId);
  },
});

const mockRuntime = runtimeHarness.runtime;

// ── MOR-4270: real ScopeController over fake channels (the transport seam) ──
type FakeScopeChannel = {
  connect: Mock<() => void>;
  disconnect: Mock<() => void>;
  state: string;
  sessionEpoch: number;
  sendRaw(message: unknown): boolean;
  onMessage(handler: (message: unknown) => void): () => void;
  onBinary(handler: (buffer: ArrayBuffer) => void): () => void;
  onStateChange(handler: (state: string) => void): () => void;
  onSessionTransition(handler: (transition: { state: string; epoch: number }) => void): () => void;
  fire(bytes: Uint8Array<ArrayBuffer>): void;
  fireMessage(message: unknown): void;
  setState(next: string): void;
};
function makeFakeScopeChannel(): FakeScopeChannel {
  const binary = new Set<(buffer: ArrayBuffer) => void>();
  const messages = new Set<(message: unknown) => void>();
  const states = new Set<(state: string) => void>();
  const sessions = new Set<(transition: { state: string; epoch: number }) => void>();
  let epoch = 0;
  const channel: FakeScopeChannel = {
    get state() { return (channel as { transport?: string }).transport ?? 'disconnected'; },
    set state(next: string) { (channel as { transport?: string }).transport = next; },
    sessionEpoch: 0,
    connect: vi.fn(() => {
      if ((channel as { transport?: string }).transport === 'connected') return;
      (channel as { transport?: string }).transport = 'connected';
      channel.sessionEpoch += 1;
      const transition = { state: 'connected', epoch: channel.sessionEpoch };
      for (const update of states) update(transition.state);
      for (const update of sessions) update(transition);
    }),
    disconnect: vi.fn(() => {
      (channel as { transport?: string }).transport = 'disconnected';
      for (const update of states) update('disconnected');
      for (const update of sessions) update({ state: 'disconnected', epoch: channel.sessionEpoch });
    }),
    sendRaw: vi.fn(() => true),
    onMessage(handler) { messages.add(handler); return () => { messages.delete(handler); }; },
    onBinary(handler) { binary.add(handler); return () => { binary.delete(handler); }; },
    onStateChange(handler) { states.add(handler); return () => { states.delete(handler); }; },
    onSessionTransition(handler) { sessions.add(handler); return () => { sessions.delete(handler); }; },
    fire(bytes: Uint8Array<ArrayBuffer>) { for (const handler of binary) handler(bytes.buffer); },
    fireMessage(message: unknown) { for (const handler of messages) handler(message); },
    setState(next: string) {
      (channel as { transport?: string }).transport = next;
      const transition = { state: next, epoch: channel.sessionEpoch };
      for (const update of states) update(next);
      for (const update of sessions) update(transition);
    },
  } as FakeScopeChannel;
  return channel;
}
const harnessChannels: Record<string, FakeScopeChannel> = {};
let scopeControllerHarness = new ScopeController(
  (name: string) => {
    harnessChannels[name] ??= makeFakeScopeChannel();
    return harnessChannels[name] as unknown as WsChannel;
  },
);
runtimeHarness.runtime.scope = {
  get spanControl() { return scopeControllerHarness.spanControl; },
  set spanControl(control) { scopeControllerHarness.spanControl = control; },
  get connectionEpoch() { return scopeControllerHarness.connectionEpoch; },
  nextRequestSeq: () => scopeControllerHarness.nextRequestSeq(),
  stream: (source) => scopeControllerHarness.stream(source),
  registerPresentationDriver: (host, config) => scopeControllerHarness.registerPresentationDriver(host, config),
  subscribeTraceReceipt: (observer) => scopeControllerHarness.subscribeTraceReceipt(observer),
  snapshotHealth: (source) => scopeControllerHarness.snapshotHealth(source),
  subscribeHealth: (listener) => scopeControllerHarness.subscribeHealth(listener),
  get hardwareScopeConnected() {
    return runtimeHarness.state.mockScopeConnected ?? scopeControllerHarness.hardwareScopeConnected;
  },
  get hardwareScopeFrameLive() {
    return runtimeHarness.state.mockScopeFrameLive ?? scopeControllerHarness.hardwareScopeFrameLive;
  },
};
runtimeHarness.state.driverBridge.startHardware = () => scopeControllerHarness.hardwareScopeDriver.start();
runtimeHarness.state.driverBridge.stopHardware = (lease: unknown) => {
  void scopeControllerHarness.hardwareScopeDriver.stop(lease);
};
runtimeHarness.state.driverBridge.startAudio = () => scopeControllerHarness.audioFftDriver.start();
runtimeHarness.state.driverBridge.stopAudio = (lease: unknown) => {
  void scopeControllerHarness.audioFftDriver.stop(lease);
};
// Observes trace-receipt subscriptions through the real controller.
const traceReceiptSubscriptions: Array<(receipt: TraceReceipt) => void> = [];
let traceReceiptCreations = 0;
const capturedStreamSinks: Array<Parameters<ReturnType<ScopeController['stream']>['subscribe']>[0]> = [];
const sharedLeaseAcquisitions = vi.fn(() => runtimeHarness.state.driverBridge.startHardware());
const streamSubscriptions = { hardware: vi.fn(), audio_fft: vi.fn() };
const streamUnsubscriptions = { hardware: vi.fn(), audio_fft: vi.fn() };
function instrumentScopeHarness() {
for (const source of ['hardware', 'audio_fft'] as const) {
  const stream = scopeControllerHarness.stream(source);
  const original = stream.subscribe.bind(stream);
  stream.subscribe = (...args) => {
    streamSubscriptions[source]();
    if (source === 'hardware') capturedStreamSinks.push(args[0]);
    const stop = original(...args);
    return () => { streamUnsubscriptions[source](); stop(); };
  };
}
{
  const realSubscribe = scopeControllerHarness.subscribeTraceReceipt.bind(scopeControllerHarness);
  (scopeControllerHarness as unknown as { subscribeTraceReceipt: typeof realSubscribe })
    .subscribeTraceReceipt = (observer) => {
    traceReceiptCreations += 1;
    traceReceiptSubscriptions.push(observer);
    const stop = realSubscribe(observer);
    return () => {
      const index = traceReceiptSubscriptions.indexOf(observer);
      if (index >= 0) traceReceiptSubscriptions.splice(index, 1);
      stop();
    };
  };
}

}
instrumentScopeHarness();

const scopeCommandHarness = vi.hoisted(() => ({ dispatch: vi.fn() }));
vi.mock('$lib/runtime/commands/radio-intents', async (original) => ({
  ...await original<typeof import('$lib/runtime/commands/radio-intents')>(),
  dispatchRadioIntent: scopeCommandHarness.dispatch,
}));

// SvelteMap-backed so that a write to `state.mockScopeConnected` during a
// mounted test re-runs the panel's `$derived` chain; the plain-property
// writes the rest of this file makes keep working through the setter.
const hardwareScopeTransport = new SvelteMap<string, boolean>([['connected', true]]);
Object.defineProperty(runtimeHarness.state, 'mockScopeConnected', {
  configurable: true,
  get: () => hardwareScopeTransport.get('connected')!,
  set: (value: boolean) => hardwareScopeTransport.set('connected', value),
});
const hardwareScopeFrameLive = new SvelteMap<string, boolean>([['live', true]]);
Object.defineProperty(runtimeHarness.state, 'mockScopeFrameLive', {
  configurable: true,
  get: () => hardwareScopeFrameLive.get('live')!,
  set: (value: boolean) => hardwareScopeFrameLive.set('live', value),
});

const authorityHarness = vi.hoisted(() => {
  const state = { current: null as import('$lib/runtime/adapters/scope-adapter').SpectrumAuthority | null,
    useProductionSelector: false };
  return {
    state,
    toSpectrumAuthority: vi.fn((_state: unknown, _caps: unknown) => state.current),
    snapSpectrumFilterWidth: vi.fn((
      raw: number,
      rule: import('$lib/runtime/adapters/scope-adapter').SpectrumFilterRule | null,
    ) => {
      if (!rule) return null;
      if (rule.kind === 'table') {
        return rule.values.reduce((best: number, value: number) =>
          Math.abs(raw - value) < Math.abs(raw - best) ? value : best);
      }
      const bounded = Math.max(rule.minHz, Math.min(rule.maxHz, raw));
      const step = rule.kind === 'step' ? rule.stepHz : rule.segments[0].stepHz;
      return rule.minHz + Math.round((bounded - rule.minHz) / step) * step;
    }),
  };
});
const authorityRefreshState = new SvelteMap<string, number>([['value', 0]]);

function refreshSpectrumAuthority(): void {
  authorityRefreshState.set('value', (authorityRefreshState.get('value') ?? 0) + 1);
}

// The real runtime.state is store-backed and reactive; make the mock's
// reads participate in refreshSpectrumAuthority() pokes so panel deriveds
// re-evaluate raw identity-field changes the same way (MOR-2464).
Object.defineProperty(mockRuntime, 'state', {
  configurable: true,
  get() {
    authorityRefreshState.get('value');
    return runtimeHarness.state.currentState;
  },
});

const handlerHarness = vi.hoisted(() => {
  const vfo = Object.freeze({ onFreqChange: vi.fn() });
  const filter = Object.freeze({ onFilterWidthCommit: vi.fn() });
  return {
    vfo,
    filter,
    holdTuningGesture: vi.fn((_receiver: number): (() => void) => () => undefined),
    getVfoHandlers: vi.fn(() => vfo),
    getFilterHandlers: vi.fn(() => filter),
  };
});

type TestFilterWidthLifecycle = Readonly<{
  confirmed: number | null;
  target: number | null;
  phase: 'unavailable' | 'idle' | 'pending' | 'acknowledged' | 'confirmed';
  busy: boolean;
  outcome: { phase: 'confirmed' | 'failed' | 'timed-out' | 'cancelled'; error?: string } | null;
  presentation: {
    lifecycleId: string;
    transitionId: string;
    receiver: 0 | 1;
    sessionEpoch: number;
    target: number;
    status: 'pending' | 'acknowledged' | 'confirmed' | 'failed' | 'timed-out' | 'cancelled';
  } | null;
}>;

const idleFilterWidthLifecycle: TestFilterWidthLifecycle = Object.freeze({
  confirmed: 2_400,
  target: null,
  phase: 'idle',
  busy: false,
  outcome: null,
  presentation: null,
});
const filterWidthLifecycleState = new SvelteMap<string, TestFilterWidthLifecycle>([
  ['value', idleFilterWidthLifecycle],
]);

function setFilterWidthLifecycle(
  overrides: Partial<TestFilterWidthLifecycle>,
): void {
  filterWidthLifecycleState.set('value', Object.freeze({
    ...idleFilterWidthLifecycle,
    ...overrides,
  }));
}

function pendingFilterWidthLifecycle(target: number, receiver: 0 | 1 = 0) {
  return {
    confirmed: 2_400,
    target,
    phase: 'acknowledged' as const,
    busy: true,
    outcome: null,
    presentation: {
      lifecycleId: `width-${target}`,
      transitionId: `width-${target}-acknowledged`,
      receiver,
      sessionEpoch: 17,
      target,
      status: 'acknowledged' as const,
    },
  };
}

// MOR-2464 follow-up — the pending set_freq target the panel's optimistic
// panorama reads. SvelteMap-backed so a write re-runs the panel's `$derived`
// chain, mirroring the accessor's own reactive source. Keys '0'/'1' are the
// wire receivers `getPendingFrequencyHz` accepts.
const pendingFrequencyState = new SvelteMap<string, number | null>([
  ['0', null],
  ['1', null],
]);

function setPendingFrequency(receiver: 0 | 1, hz: number | null): void {
  pendingFrequencyState.set(String(receiver), hz);
}

// MOR-2464 follow-up — the display-only tuning-burst target the panel
// prefers ahead of pending while a local gesture is live. Same
// SvelteMap-backed harness shape as `pendingFrequencyState`.
const tuningBurstState = new SvelteMap<string, number | null>([
  ['0', null],
  ['1', null],
]);

function setTuningBurstFrequency(receiver: 0 | 1, hz: number | null): void {
  tuningBurstState.set(String(receiver), hz);
}

const passbandHarness = vi.hoisted(() => ({
  rawWidth: 2_700 as number | null,
  getFilterWidthFromRightEdgeHz: vi.fn<typeof import('$lib/radio/passband')['getFilterWidthFromRightEdgeHz']>(() => 2_700),
}));

// The fake takes its signature from the production method, so a changed argument list fails to compile here.
type SpectrumRenderArgs = Parameters<import('$lib/renderers/spectrum-renderer').SpectrumRenderer['render']>;
const spectrumRendererHarness = vi.hoisted(() => ({
  lastOptions: null as unknown as SpectrumRenderArgs[4],
  constructed: 0,
  resolveColorRolesCalls: 0,
  render: vi.fn((...args: SpectrumRenderArgs) => {
    spectrumRendererHarness.lastOptions = args[4];
  }),
  setAvgEnabled: vi.fn(),
  setPeakHoldEnabled: vi.fn(),
  forget: vi.fn(),
}));

const audioPaint = vi.hoisted(() => vi.fn());
vi.mock('../../../components-v2/panels/audio-scope/audio-spectrum-renderer', async (original) => {
  const actual = await original<typeof import('../../../components-v2/panels/audio-scope/audio-spectrum-renderer')>();
  return { ...actual, renderAudioSpectrum: (...args: Parameters<typeof actual.renderAudioSpectrum>) => {
    audioPaint(...args);
    return actual.renderAudioSpectrum(...args);
  } };
});

const appTxHostHarness = vi.hoisted(() => ({
  controller: null as ManagedAppTxController | null,
}));

vi.mock('$lib/runtime/frontend-runtime', () => ({
  presentationResources: {
    configure: vi.fn(),
    acquire: vi.fn(() => runtimeHarness.state.driverBridge.startAudio()),
    release: vi.fn((lease: unknown) => runtimeHarness.state.driverBridge.stopAudio(lease)),
  },
  runtime: runtimeHarness.runtime,
}));

vi.mock('$lib/runtime/adapters/scope-adapter', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/adapters/scope-adapter')>();
  return {
    ...actual,
    toSpectrumAuthority: (...args: Parameters<typeof actual.toSpectrumAuthority>) => {
      authorityRefreshState.get('value');
      return authorityHarness.state.useProductionSelector
        ? actual.toSpectrumAuthority(...args)
        : authorityHarness.toSpectrumAuthority(...args);
    },
    snapSpectrumFilterWidth: authorityHarness.snapSpectrumFilterWidth,
  };
});

vi.mock('$lib/runtime/adapters/panel-adapters', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/adapters/panel-adapters')>();
  return {
    ...actual,
    getVfoHandlers: handlerHarness.getVfoHandlers,
    holdTuningGesture: handlerHarness.holdTuningGesture,
    getFilterHandlers: handlerHarness.getFilterHandlers,
    getFilterWidthCommandLifecycle: () => filterWidthLifecycleState.get('value')!,
    getPendingFrequencyHz: (receiver: 0 | 1) =>
      pendingFrequencyState.get(String(receiver)) ?? null,
    // Delegates to the REAL accumulator publication first so reactive
    // seam tests can drive a real accumulator; the SvelteMap stands in
    // only when no real burst is live.
    getTuningBurstFrequencyHz: (receiver: 0 | 1) =>
      actual.getTuningBurstFrequencyHz(receiver)
      ?? tuningBurstState.get(String(receiver))
      ?? null,
  };
});

vi.mock('$lib/renderers/spectrum-renderer', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/renderers/spectrum-renderer')>();
  class SpectrumRenderer {
    constructor() { spectrumRendererHarness.constructed++; }
    setAvgEnabled = spectrumRendererHarness.setAvgEnabled;
    setPeakHoldEnabled = spectrumRendererHarness.setPeakHoldEnabled;
    forget = spectrumRendererHarness.forget;
    render = spectrumRendererHarness.render;
  }
  return {
    ...actual,
    resolveSpectrumColorRoles: (...args: Parameters<typeof actual.resolveSpectrumColorRoles>) => {
      spectrumRendererHarness.resolveColorRolesCalls++;
      return actual.resolveSpectrumColorRoles(...args);
    },
    SpectrumRenderer,
  };
});

vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => appTxHostHarness.controller,
}));

vi.mock('$lib/stores/radio.svelte', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/stores/radio.svelte')>(),
  patchActiveReceiver: vi.fn(),
  patchReceiver: vi.fn(),
}));

vi.mock('$lib/stores/tuning.svelte', () => ({
  snapToStep: vi.fn((hz: number) => hz),
  tuneBy: vi.fn(() => 0),
  getTuningStep: vi.fn(() => runtimeHarness.state.tuningStep),
  adjustTuningStep: vi.fn(),
  isAutoStep: vi.fn(() => true),
  formatStep: vi.fn(() => '100 Hz'),
}));

vi.mock('$lib/stores/capabilities.svelte', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/stores/capabilities.svelte')>(),
  hasCapability: vi.fn((name: string) => name === 'scope'),
  hasDualReceiver: vi.fn(() => false),
}));

vi.mock('$lib/radio/passband', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/radio/passband')>(),
  getFilterWidthFromRightEdgeHz: passbandHarness.getFilterWidthFromRightEdgeHz,
}));

vi.mock('../passband-geometry', () => ({
  getPassbandGeometry: vi.fn((
    edges: import('$lib/radio/passband').PassbandEdges | null,
    spanHz: number,
    widthPx: number,
    tunePx?: number,
  ) => {
    if (!edges || edges.highHz <= edges.lowHz || spanHz <= 0 || widthPx <= 0) return null;
    const projectedWidth = (edges.highHz - edges.lowHz) / 100;
    const center = tunePx ?? widthPx / 2;
    return {
      leftPx: center - projectedWidth / 2,
      rightPx: center + projectedWidth / 2,
      widthPx: projectedWidth,
    };
  }),
}));

vi.mock('$lib/runtime/props/panel-props', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/runtime/props/panel-props')>(),
  resolveFilterModeConfig: vi.fn((caps: { filterConfig?: Record<string, unknown> }, mode: string) =>
    caps.filterConfig?.[mode] ?? null),
}));

// ---------------------------------------------------------------------------
// Import component after mocks
// ---------------------------------------------------------------------------

import { WaterfallRenderer, type WaterfallOptions } from '$lib/renderers/waterfall-renderer';
import SpectrumPanel from '../SpectrumPanel.svelte';
import spectrumPanelSource from '../SpectrumPanel.svelte?raw';
import {
  createTuningAccumulator,
  resetSharedTuningAccumulatorForTests,
} from '$lib/runtime/commands/tuning-accumulator';
import {
  defaultSpectrumColorRoles,
  spectrumColorRolesToOptions,
} from '$lib/renderers/spectrum-renderer';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
const authorityPluginSource = readFileSync(
  resolve(process.cwd(), 'scripts/radio-authority-eslint-plugin.mjs'),
  'utf8',
);
const authorityContractSource = readFileSync(
  resolve(process.cwd(), '../docs/internals/ui-radio-control-contract.toml'),
  'utf8',
);
import {
  deriveScopeIndicatorState,
  indicatorTone,
} from '../../../components-v2/layout/StatusBar.svelte';
import statusBarSource from '../../../components-v2/layout/StatusBar.svelte?raw';
import { IC7300_CAPABILITIES, IC7300_STATE } from '../../../lib/runtime/adapters/__tests__/fixtures/ic7300-profile';
import type { Capabilities } from '$lib/types/capabilities';
import type { RadioHealthPublic, ServerState } from '$lib/types/state';
import bandPlanGoldens from './fixtures/band-plan-responses.json';
import { resetBandPlanRegionForTests } from '$lib/stores/band-plan-region.svelte';

// MOR-2497 (post-#3519): the captured IC-7300 capabilities predate
// `pbtStepHz`, so AS CAPTURED they are the legacy payload — not what these
// production-selector tests mean to drive. The JSON stays a byte-faithful
// capture (re-deriving it needs the live radio, per its provenance header),
// so the payload the server serializes TODAY is composed here instead: the
// capture plus the per-mode twin-PBT steps `rigs/ic7300.toml` declares and
// `_serialize_filter_config` publishes — 50 Hz for SSB/CW/RTTY, 200 for AM,
// none for FM.
const IC7300_STEPPED_CAPABILITIES = {
  ...IC7300_CAPABILITIES,
  filterConfig: Object.fromEntries(
    Object.entries(IC7300_CAPABILITIES.filterConfig ?? {}).map(([mode, config]) => [
      mode,
      mode === 'FM' ? config : { ...config, pbtStepHz: mode === 'AM' ? 200 : 50 },
    ]),
  ),
} as Capabilities;

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

let components: ReturnType<typeof mount>[] = [];
let txHarness: ManagedAppTxHarness;
const harnessLeases: unknown[] = [];

// MOR-4256 review: the authority fixtures satisfy the producer's real
// `SpectrumAuthority` contract (scope-adapter) — including the full
// `ScopeControlsViewModel` — instead of a re-guessed structural copy.
const defaultRule: SpectrumFilterRule = Object.freeze({
  kind: 'step', minHz: 100, maxHz: 5_000, stepHz: 100,
});

// Default scope mode is CENTER (0): SCROLL-C (2) is a radio-owned window since #4565, so a test that wants
// S-C/FIX/S-F must say so. (Until 2026-11-15 the default was 2 and silently stood in for CENTER.)
function testScopeControls(modeValue = 0, spanValue = 3): ScopeControlsViewModel {
  const field = <T,>(value: T) => Object.freeze({
    reading: Object.freeze({ status: 'known' as const, value }),
    availability: Object.freeze({ structural: true, operational: true }),
  });
  return Object.freeze({
    mode: field(modeValue),
    edge: field(1),
    span: field(spanValue),
    speed: field(0),
    hold: field(false),
    refDb: field(0),
    refRange: null,
    dual: field(false),
    receiver: field(0),
    duringTx: field(false),
    centerType: field(0),
    vbwNarrow: field(false),
    rbw: field(0),
  });
}

function authority(overrides: Partial<Omit<SpectrumAuthority, 'digest'>> = {}): SpectrumAuthority {
  const core = {
    providerGeneration: 17,
    receiver: 0 as const,
    frequencyHz: 14_050_250,
    mode: 'USB',
    filter: 'FIL1',
    filterWidthHz: 2_400,
    filterWidthDisplay: { state: 'known', hz: 2_400, stale: false } as FilterWidthDisplay,
    filterShape: 1,
    ifShiftHz: 0,
    pbtInnerHz: 0,
    pbtOuterHz: 0,
    dataMode: 0,
    rule: defaultRule,
    scopeControls: testScopeControls(),
    ...overrides,
  };
  return Object.freeze({ ...core, digest: JSON.stringify(core) });
}

function freshPbtOnlyIc7300State() {
  const captured = structuredClone(IC7300_STATE);
  const { ifShift: _rawIfShift, ...mainWithoutRawIfShift } = captured.main!;
  const fieldStatus = { ...captured.fieldStatus };
  delete fieldStatus['main.ifShift'];
  const fresh = (path: string) => ({
    observed: true, freshness: 'fresh', availability: 'available', storePath: path,
  });
  return {
    ...captured,
    main: {
      ...mainWithoutRawIfShift,
      mode: 'AM',
      filterWidth: 10_000,
      pbtInner: 128,
      pbtOuter: 128,
    },
    fieldStatus: {
      ...fieldStatus,
      'main.mode': fresh('main.mode'),
      'main.filterWidth': fresh('main.filterWidth'),
      'main.pbtInner': fresh('main.pbtInner'),
      'main.pbtOuter': fresh('main.pbtOuter'),
    },
  };
}

/** Frame overrides encoded onto the real wire layout and fired through the fake channel. */
type EmitOverrides = {
  receiver?: number;
  mode?: number;
  startFreq?: number;
  endFreq?: number;
  outOfRange?: boolean;
  pixels?: Uint8Array | null;
  sequence?: number;
  sentAtMs?: number;
  coverageStartHz?: number;
  coverageEndHz?: number;
};
function encodeScopeWire(overrides: EmitOverrides): Uint8Array<ArrayBuffer> {
  const supplied = overrides.pixels === undefined ? new Uint8Array(475).fill(64) : overrides.pixels;
  const pixels = supplied?.length ? supplied : null;
  const iq = (runtimeHarness.state.currentCaps as { scopeSource?: string })?.scopeSource === 'sdr';
  return new Uint8Array(scopeWire({ source: iq ? 'iq_fft' : 'radio', receiver: iq ? null : overrides.receiver ?? 0,
    sourceId: iq ? 'iq_fft' : 'radio', viewStartHz: overrides.startFreq ?? 14_000_000,
    viewEndHz: overrides.endFreq ?? 14_100_000, seq: overrides.sequence ?? 1, sentAtMs: overrides.sentAtMs,
    coverageStartHz: overrides.coverageStartHz, coverageEndHz: overrides.coverageEndHz,
    outOfRange: overrides.outOfRange ?? false, pixels }));
}
function emitFrame(overrides: EmitOverrides = {}): EmitOverrides {
  const frame: EmitOverrides = {
    receiver: 0, mode: 0, startFreq: 14_000_000, endFreq: 14_100_000,
    outOfRange: false, ...overrides,
  };
  const pixels = (overrides.pixels ?? new Uint8Array(475).fill(64)) as Uint8Array;
  harnessChannels.scope ??= makeFakeScopeChannel();
  scopeControllerHarness.stream('hardware').setMode(frame.mode ?? 0);
  harnessChannels.scope.fire(encodeScopeWire(frame));
  flushSync();
  return { ...frame, pixels };
}

// MOR-4206: the waterfall paints from a requestAnimationFrame callback (the
// rAF stub above defers it to a macrotask), so a delivered frame's row exists
// only after one timer turn. Await this after a delivery the test expects to
// have painted; without it only the LAST delivered frame would be pending.
function flushWaterfallPaint(): Promise<void> {
  return new Promise((resolve) => { setTimeout(resolve, 0); });
}

function rect(element: Element, left = 0, width = 200): void {
  Object.defineProperty(element, 'getBoundingClientRect', {
    configurable: true,
    value: vi.fn(() => ({
      x: left, y: 0, left, top: 0, right: left + width, bottom: 100,
      width, height: 100, toJSON: () => ({}),
    })),
  });
}

function pointer(
  element: EventTarget,
  type: 'pointerdown' | 'pointermove' | 'pointerup' | 'pointercancel' | 'lostpointercapture',
  pointerId: number,
  clientX: number,
  init: Partial<PointerEventInit> = {},
): void {
  element.dispatchEvent(new PointerEvent(type, {
    bubbles: true,
    cancelable: true,
    button: 0,
    pointerId,
    clientX,
    clientY: 20,
    ...init,
  }));
  flushSync();
}

function verticalRect(element: Element, top: number, height: number): void {
  Object.defineProperty(element, 'getBoundingClientRect', {
    configurable: true,
    value: vi.fn(() => ({
      x: 0, y: top, left: 0, top, right: 800, bottom: top + height,
      width: 800, height, toJSON: () => ({}),
    })),
  });
}

function prepareGeometry(target: HTMLElement, width = 200): {
  spectrum: HTMLElement;
  waterfall: HTMLElement;
} {
  const spectrum = target.querySelector<HTMLElement>('.spectrum-area')!;
  const waterfall = target.querySelector<HTMLElement>('.waterfall-content')!;
  rect(spectrum, 0, width);
  rect(waterfall, 0, width);
  const canvas = waterfall.querySelector('canvas');
  if (canvas) rect(canvas, 0, width);
  return { spectrum, waterfall };
}

function wheelAt(target: Element, time: number, init: WheelEventInit & { momentum?: boolean } = {}): boolean {
  const event = new WheelEvent('wheel', {
    bubbles: true, cancelable: true, clientX: 100, clientY: 50, deltaY: -100, ...init,
  });
  Object.defineProperty(event, 'timeStamp', { value: time });
  Object.defineProperty(event, 'momentum', { value: init.momentum });
  target.dispatchEvent(event);
  return event.defaultPrevented;
}

function mountPanel(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(SpectrumPanel, { target, props });
  flushSync();
  components.push(component);
  return target;
}

/**
 * The ‹ › arrow keys of the SPAN group, found by the group's visible label
 * and the glyph — never by tooltip text.
 */
function spanArrow(root: HTMLElement, glyph: '◀' | '▶') {
  const group = Array.from(root.querySelectorAll<HTMLElement>('.step-group'))
    .find((candidate) => candidate.querySelector('.toolbar-label')?.textContent === 'SPAN')!;
  return Array.from(group.querySelectorAll<HTMLButtonElement>('button'))
    .find((key) => key.textContent === glyph)!;
}

beforeEach(() => {
  localStorage.removeItem('rigplane-auto-floor');
  HTMLCanvasElement.prototype.getContext = vi.fn(panelCanvasContext) as any;
  components = [];
  traceReceiptCreations = 0;
  capturedStreamSinks.length = 0;
  panelEffects.runs.clear(); panelEffects.origins.clear();
  for (const name of Object.keys(harnessChannels)) {
    const channel = harnessChannels[name]!;
    channel.disconnect();
  }
  for (const name of Object.keys(harnessChannels)) delete harnessChannels[name];
  scopeControllerHarness = new ScopeController(name => {
    harnessChannels[name] ??= makeFakeScopeChannel();
    return harnessChannels[name] as unknown as WsChannel;
  });
  traceReceiptSubscriptions.length = 0;
  instrumentScopeHarness();
  storageMap.clear();
  txHarness = new ManagedAppTxHarness();
  appTxHostHarness.controller = txHarness.controller;
  runtimeHarness.state.capturedHardwareFrame = null;
  runtimeHarness.state.capturedDxMessage = null;
  runtimeHarness.state.mockScopeConnected = true;
  runtimeHarness.state.mockScopeFrameLive = true;
  runtimeHarness.state.tuningStep = 1_000;
  runtimeHarness.state.nextLeaseId = 0;
  runtimeHarness.state.hardwareUnsubscribe = vi.fn();
  runtimeHarness.state.dxUnsubscribe = vi.fn();
  runtimeHarness.state.currentState = Object.freeze({ source: 'test-state', providerGeneration: 17, active: 'MAIN' });
  runtimeHarness.state.currentRadioHealth = null;
  runtimeHarness.state.currentCaps = Object.freeze({ source: 'test-capabilities' });
  runtimeHarness.state.currentSession = { state: 'connected', epoch: 1 };
  authorityHarness.state.current = authority();
  authorityHarness.state.useProductionSelector = false;
  setFilterWidthLifecycle({});
  pendingFrequencyState.set('0', null);
  pendingFrequencyState.set('1', null);
  tuningBurstState.set('0', null);
  tuningBurstState.set('1', null);
  resetSharedTuningAccumulatorForTests();
  passbandHarness.rawWidth = 2_700;
  passbandHarness.getFilterWidthFromRightEdgeHz.mockImplementation(() => passbandHarness.rawWidth);
  spectrumRendererHarness.lastOptions = null as unknown as SpectrumRenderArgs[4];
  vi.clearAllMocks();
});

afterEach(async () => {
  await Promise.all(components.map((c) => unmount(c)));
  for (const lease of harnessLeases.splice(0)) mockRuntime.releaseHardwareScope(lease);
  expect(txHarness.trace()).toEqual([]);
  expect(txHarness.listenerCount()).toBe(0);
  appTxHostHarness.controller = null;
  document.body.innerHTML = '';
  radio.current = null; clearCapabilities();
  vi.unstubAllEnvs();
});

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('Panorama wheel pan (MOR-6998)', () => {
  function setup(mode = 1) {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-7300' });
    function confirm(frequencyHz: number, nextMode = mode) {
      authorityHarness.state.current = authority({ frequencyHz, scopeControls: testScopeControls(nextMode) });
      refreshSpectrumAuthority();
      flushSync();
    }
    confirm(14_050_000);
    const target = mountPanel();
    emitFrame({ mode });
    const panel = target.querySelector('.spectrum-panel')!;
    const gates = () => JSON.parse(panel.getAttribute('data-passband-gates')!) as ScopePassbandDiagnostics;
    const subscription = () => panel.getAttribute('data-scope-subscription');
    const { spectrum, waterfall } = prepareGeometry(target, 500);
    for (const plot of [spectrum, waterfall]) Object.defineProperty(plot, 'clientWidth', { value: 1_000 });
    const zoom = (direction = 'in') => {
      target.querySelector<HTMLButtonElement>(`[data-testid="scope-zoom-${direction}"]`)!.click();
      flushSync();
    };
    function pan(dx: number, plot = spectrum, time = 0) {
      expect(wheelAt(plot, time, { deltaX: dx, deltaY: 0 })).toBe(true);
      flushSync();
    }
    return { target, spectrum, waterfall, confirm, gates, subscription, zoom, pan };
  }

  it.each([1, 2, 3])('moves both edges inside live data in mode %i and tunes through the crop', async mode => {
    const { target, spectrum, waterfall, gates, subscription, zoom, pan } = setup(mode);
    const before = subscription();
    pan(50);
    expect(gates()).toMatchObject({ viewStartHz: 14_000_000, viewEndHz: 14_100_000 });
    zoom(); zoom(); zoom();
    await flushWaterfallPaint();
    const sent = (harnessChannels.scope.sendRaw as unknown as Mock).mock.calls.length;
    const update = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    const clear = vi.spyOn(WaterfallRenderer.prototype, 'clear');
    try {
      pan(50, spectrum, 300);
      await flushWaterfallPaint();
      expect(gates()).toMatchObject({ viewStartHz: 14_044_375, viewEndHz: 14_056_875, freqHz: 14_050_000 });
      const projected = { centerHz: 14_050_625, spanHz: 12_500, sampleSpanHz: 100_000, panoramaShiftHz: 625 };
      expect(spectrumRendererHarness.lastOptions).toMatchObject(projected);
      expect(update.mock.calls.at(-1)?.[0]).toMatchObject(projected);
      expect(push).not.toHaveBeenCalled();
      expect(clear).not.toHaveBeenCalled();
      expect(target.querySelector<HTMLElement>('.waterfall-content .tune-line')!.style.left).toBe('45%');
    } finally {
      update.mockRestore(); push.mockRestore(); clear.mockRestore();
    }
    pan(-100, waterfall, 600);
    emitFrame({ mode, sequence: 2 });
    expect(gates()).toMatchObject({ viewStartHz: 14_043_125, viewEndHz: 14_055_625, freqHz: 14_050_000 });
    expect(subscription()).toBe(before);
    expect(harnessChannels.scope.sendRaw).toHaveBeenCalledTimes(sent);
    expect(scopeCommandHarness.dispatch.mock.calls).toEqual([]);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
    expect(runtimeHarness.state.tuningStep).toBe(1_000);
    pointer(spectrum, 'pointerdown', 1, 400);
    pointer(spectrum, 'pointerup', 1, 400);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_053_000, 0);
  });

  it('keeps panning during horizontal momentum', () => {
    const { spectrum, gates, zoom, pan } = setup();
    zoom(); zoom(); zoom();
    pan(50);
    expect(wheelAt(spectrum, 10, { deltaX: 40, deltaY: 0, momentum: true })).toBe(true);
    flushSync();
    expect(gates().viewStartHz).toBe(14_044_875);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
  });

  it('clamps to coverage, reverses without overshoot and keeps fractional Hz', () => {
    const { spectrum, gates, zoom, pan } = setup(2);
    emitFrame({ mode: 2, sequence: 2, coverageStartHz: 14_010_000, coverageEndHz: 14_090_000 });
    zoom(); zoom();
    pan(9_000);
    expect(gates()).toMatchObject({ viewStartHz: 14_065_000, viewEndHz: 14_090_000 });
    for (let i = 1; i <= 4; i++) pan(-0.01, spectrum, i);
    expect(gates().viewEndHz).toBeCloseTo(14_089_999, 5);
    expect(wheelAt(spectrum, 300, { shiftKey: true, deltaY: -3, deltaMode: 2 })).toBe(true);
    flushSync();
    expect(gates()).toMatchObject({ viewStartHz: 14_010_000, viewEndHz: 14_035_000 });
    emitFrame({ mode: 2, sequence: 3, startFreq: 14_020_000, endFreq: 14_120_000 });
    expect(gates()).toMatchObject({ viewStartHz: 14_020_000, viewEndHz: 14_045_000 });
    // The same gesture goes on from the new position after the radio moves its edges.
    expect(wheelAt(spectrum, 310, { deltaX: 100, deltaY: 0 })).toBe(true);
    flushSync();
    expect(gates()).toMatchObject({ viewStartHz: 14_022_500, viewEndHz: 14_047_500 });
    emitFrame({ mode: 2, sequence: 4, startFreq: 14_040_000, endFreq: 14_060_000 });
    expect(gates()).toMatchObject({ viewStartHz: 14_040_000, viewEndHz: 14_060_000 });
    emitFrame({ mode: 2, sequence: 5 });
    expect(gates()).toMatchObject({ viewStartHz: 14_000_000, viewEndHz: 14_100_000 });
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
  });

  it('pans into the covered data from a crop that starts outside it, only in that direction', () => {
    const { gates, zoom, pan } = setup(2);
    zoom(); zoom();
    emitFrame({ mode: 2, sequence: 2, coverageStartHz: 14_040_000, coverageEndHz: 14_090_000 });
    pan(-100);
    expect(gates()).toMatchObject({ viewStartHz: 14_037_500, viewEndHz: 14_062_500 });
    pan(100, undefined, 300);
    expect(gates()).toMatchObject({ viewStartHz: 14_040_000, viewEndHz: 14_065_000 });
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
  });

  it('does not adopt an optimistic tuning target as the start of a pan', () => {
    const { spectrum, gates, zoom, pan } = setup();
    zoom();
    setPendingFrequency(0, 14_055_000);
    flushSync();
    pan(100);
    setPendingFrequency(0, null);
    flushSync();
    expect(gates().viewStartHz).toBe(14_025_000);
    pan(100, spectrum, 300);
    expect(gates().viewStartHz).toBe(14_030_000);
  });

  it('clears a SCROLL-C pin on SPAN and waits for the new width before panning', () => {
    const { gates, zoom, pan, spectrum } = setup(2);
    zoom(); pan(100);
    expect(gates().viewStartHz).toBe(14_030_000);
    mockRuntime.scope.spanControl!.step(-1);
    flushSync();
    expect(gates()).toMatchObject({ viewStartHz: 14_000_000, viewEndHz: 14_100_000 });
    zoom();
    pan(100, spectrum, 300);
    expect(gates().viewStartHz).toBe(14_025_000);
  });

  it('keeps the VFO off screen until confirmed motion, pages at either edge and centres a jump', () => {
    const { target, gates, confirm, zoom, pan } = setup();
    zoom(); zoom();
    pan(1_000);
    setPendingFrequency(0, 14_030_000);
    setTuningBurstFrequency(0, 14_035_000);
    emitFrame({ mode: 1, sequence: 2 });
    expect(gates()).toMatchObject({ viewStartHz: 14_062_500, tuneVisible: false, overlay: false });
    expect(target.querySelector('.waterfall-content .tune-line')).toBeNull();
    setPendingFrequency(0, null);
    setTuningBurstFrequency(0, null);
    confirm(14_049_000);
    expect(gates()).toMatchObject({ viewStartHz: 14_040_250, viewEndHz: 14_065_250 });
    confirm(14_065_000);
    expect(gates().viewStartHz).toBe(14_040_250);
    confirm(14_075_000);
    expect(gates()).toMatchObject({ viewStartHz: 14_058_750, viewEndHz: 14_083_750 });
    confirm(14_020_000);
    expect(gates()).toMatchObject({ viewStartHz: 14_007_500, viewEndHz: 14_032_500 });
  });

  it('zooms about the chosen centre and releases the pin at full width or a mode change', () => {
    const { gates, confirm, zoom, pan } = setup();
    zoom(); pan(200); zoom();
    expect(gates()).toMatchObject({ viewStartHz: 14_047_500, viewEndHz: 14_072_500 });
    zoom('out'); zoom('out'); zoom();
    expect(gates()).toMatchObject({ viewStartHz: 14_025_000, viewEndHz: 14_075_000 });
    pan(200);
    confirm(14_050_000, 3);
    expect(gates()).toMatchObject({ viewStartHz: 14_000_000, viewEndHz: 14_100_000 });
  });

  it('translates the drag preview from the confirmed VFO on a manual crop', () => {
    const { spectrum, gates, zoom, pan } = setup();
    zoom(); pan(200);
    pointer(spectrum, 'pointerdown', 3, 300);
    pointer(window, 'pointermove', 3, 250);
    expect(gates()).toMatchObject({ viewStartHz: 14_040_000, viewEndHz: 14_090_000 });
    pointer(window, 'pointerup', 3, 250);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenLastCalledWith(14_055_000, 0);
  });

  it.each(['receiver', 'source'])('does not restore the pin after a %s change', change => {
    const { gates, zoom, pan, confirm } = setup();
    zoom(); pan(200);
    expect(gates().viewStartHz).toBe(14_035_000);
    const caps = runtimeHarness.state.currentCaps;
    if (change === 'receiver') {
      authorityHarness.state.current = authority({ receiver: 1, frequencyHz: 14_050_000, scopeControls: testScopeControls(1) });
      refreshSpectrumAuthority();
    } else {
      runtimeHarness.state.currentCaps = { scopeSource: 'sdr', scopeSources: ['radio', 'iq_fft'], scopeDefaultSourceId: 'iq_fft' };
    }
    flushSync();
    runtimeHarness.state.currentCaps = caps;
    confirm(14_050_000);
    emitFrame({ mode: 1, sequence: 2 });
    expect(gates()).toMatchObject({ viewStartHz: 14_000_000, viewEndHz: 14_100_000 });
  });
});

describe('Panorama wheel tuning (MOR-6998)', () => {
  const tune = handlerHarness.vfo.onFreqChange;
  function plots(step = 1_000) {
    runtimeHarness.state.tuningStep = step;
    authorityHarness.state.current = authority({ frequencyHz: 7_191_000 });
    const target = mountPanel();
    emitFrame({ startFreq: 7_166_000, endFreq: 7_216_000, pixels: new Uint8Array(475).fill(64) });
    return { target, ...prepareGeometry(target) };
  }

  function expectFreshNotch(plot: Element, time: number, step = 1_000) {
    expect(tune).not.toHaveBeenCalled();
    expect(wheelAt(plot, time)).toBe(true);
    expect(tune).toHaveBeenCalledExactlyOnceWith(7_191_000 + step, 0, 'step');
    tune.mockClear();
  }

  describe.each(['spectrum', 'waterfall'] as const)('%s', (surface) => {
    describe.each([10, 100, 1_000])('STEP %i', (step) => {
      it.each([50, -50, 0])('does not tune for (%i, 0)', (deltaX) => {
        const plot = plots(step)[surface];
        expect(wheelAt(plot, 0, { deltaX, deltaY: 0 })).toBe(deltaX !== 0);
        expectFreshNotch(plot, 250, step);
      });
    });

    it('emits one step per notch and one for the vertical trackpad sequence', () => {
      const plot = plots()[surface];
      const notches = [{ deltaY: -4.000244 }, { deltaY: -4.000244 },
        { deltaY: -0.1, deltaMode: 1 }, { deltaY: -33.33 }, { deltaY: -100 }];
      for (const [i, init] of notches.entries()) {
        expect(wheelAt(plot, i * 100, init)).toBe(true);
        expect(tune).toHaveBeenCalledTimes(i + 1);
        expect(tune).toHaveBeenLastCalledWith(7_192_000, 0, 'step');
      }
      for (const [i, deltaY] of [-2, -8, -8, -8, -2, -8, -8, -8].entries()) {
        expect(wheelAt(plot, 650 + i * 10, { deltaX: deltaY === -2 ? 1 : 0, deltaY })).toBe(true);
      }
      expect(tune).toHaveBeenCalledTimes(notches.length + 1);
      expect(tune).toHaveBeenLastCalledWith(7_192_000, 0, 'step');
    });

    it.each([
      { flick: 'hard', pixels: [80, 64, 51, 41, 33, 26, 21, 17, 13, 11, 9, 7, 5, 4, 4, 3, 2, 2, 1, 1], leaks: 3 },
      { flick: 'gentle', pixels: [12, 11, 10, 9, 8, 7, 6, 5, 5, 4, 4, 3, 3, 2, 2, 2, 1, 1], leaks: 1 },
    ])('cuts the $flick tail and resumes on a push', ({ pixels, leaks }) => {
      const plot = plots()[surface];
      for (const [i, y] of pixels.entries()) {
        expect(wheelAt(plot, i * 10, { deltaY: -y })).toBe(true);
        if (i >= 2) expect(tune).toHaveBeenCalledTimes(leaks);
      }
      expect(wheelAt(plot, pixels.length * 10, { deltaY: -32 })).toBe(true);
      expect(tune).toHaveBeenCalledTimes(leaks + 1);
    });

    it('uses the browser flag for both deliberate and coasting packets', () => {
      const plot = plots()[surface];
      for (const [i, deltaY] of [-64, -56, -48, -40, -32, -100, -24, -8].entries()) {
        expect(wheelAt(plot, i * 10, { deltaY, momentum: i === 5 || i === 6 })).toBe(true);
      }
      expect(tune).toHaveBeenCalledTimes(5);
    });

    it('keeps slow jittery scrolling and mouse notch trains working', () => {
      const plot = plots()[surface];
      for (let i = 0; i < 50; i++) wheelAt(plot, i * 10, { deltaY: i % 2 ? 3 : 4 });
      expect(tune).toHaveBeenCalledTimes(5);
      const counts = [5, 4, 3, 2, 1];
      for (let i = 0; i < 5; i++) wheelAt(plot, 800 + i * 10, { deltaY: 100 });
      for (const [i, n] of counts.entries()) wheelAt(plot, 1_100 + i * 10, { deltaY: n * 4.000244 });
      for (const [i, n] of counts.entries()) wheelAt(plot, 1_400 + i * 10, { deltaY: n, deltaMode: 1 });
      expect(tune).toHaveBeenCalledTimes(20);
    });

    it('keeps ambiguous and horizontal sequences from tuning', () => {
      const plot = plots()[surface];
      const sequences: WheelEventInit[][] = [
        [{ deltaX: 20, deltaY: -40 }, { deltaX: 40, deltaY: -20 }],
        [{ deltaX: 40, deltaY: -20 }, { deltaX: 20, deltaY: -40 }],
        [{ deltaX: 5, deltaY: 0 }, { deltaY: -4.000244 }],
        [{ deltaX: -50, deltaY: 0 }, { deltaY: -100 }, { deltaY: -100 }],
        [{ deltaY: -4 }, { deltaX: 20, deltaY: 0 }, { deltaX: 50, deltaY: 0 }],
        [{ shiftKey: true }, { deltaY: -100 }],
      ];
      let time = 0;
      for (const sequence of sequences) {
        for (const init of sequence) {
          time += 10;
          expect(wheelAt(plot, time, init)).toBe(true);
        }
        expectFreshNotch(plot, time + 250);
        time += 500;
      }
    });

    it('leaves modifiers, buttons and invalid packets alone', () => {
      const plot = plots()[surface];
      let time = 0;
      for (const init of [{ ctrlKey: true }, { metaKey: true }, { altKey: true },
        { buttons: 1 }, { deltaMode: 3 }]) {
        expect(wheelAt(plot, time, init)).toBe(false);
        expectFreshNotch(plot, time + 250);
        time += 500;
      }
      expect(wheelAt(plot, time, { cancelable: false })).toBe(false);
      expect(tune).toHaveBeenCalledExactlyOnceWith(7_192_000, 0, 'step');
    });

    it('drops a latched target after the pointer leaves the plot', () => {
      const plot = plots()[surface];
      expect(wheelAt(plot, 0, { deltaY: -2 })).toBe(true);
      expect(wheelAt(plot, 10, { clientX: 201 })).toBe(false);
      expect(wheelAt(plot, 20)).toBe(false);
      expectFreshNotch(plot, 270);
    });
  });

  it('keeps gestures from the page, axis, scales, separator and controls off the plots', () => {
    const { target, spectrum, waterfall } = plots();
    const separator = target.querySelector('.spectrum-split-separator')!;
    let time = 0;
    for (const origin of [document.body, target.querySelector('.freq-axis')!, target.querySelector('.db-scale')!,
      target.querySelector('.waterfall-scale')!, separator, spectrum.querySelector('button')!,
      waterfall.querySelector('button')!]) {
      const plot = waterfall.contains(origin) ? waterfall : spectrum;
      expect(wheelAt(origin, time)).toBe(origin === separator);
      expect(wheelAt(plot, time + 20)).toBe(false);
      expectFreshNotch(plot, time + 270);
      time += 520;
    }
  });

  it('does not transfer a gesture between plots', () => {
    const { spectrum, waterfall } = plots();
    expect(wheelAt(spectrum, 0, { deltaY: -2 })).toBe(true);
    expect(wheelAt(waterfall, 10)).toBe(false);
    expect(wheelAt(spectrum, 20)).toBe(false);
    expectFreshNotch(spectrum, 270);
    expectFreshNotch(waterfall, 520);
  });

  it.each(['session', 'provider', 'mode', 'scope mode', 'blur', 'hidden', 'source', 'receiver'])(
    'drops the wheel tail across a %s transition', (change) => {
      const { spectrum } = plots();
      expect(wheelAt(spectrum, 0, { deltaY: -8 })).toBe(true);
      if (change === 'blur') window.dispatchEvent(new Event('blur'));
      else if (change === 'hidden') {
        const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
        try { document.dispatchEvent(new Event('visibilitychange')); } finally { hidden.mockRestore(); }
      } else if (change === 'session') runtimeHarness.state.currentSession.epoch++;
      else if (change === 'source') {
        runtimeHarness.state.currentCaps = { scopeSource: 'sdr', scopeSources: ['radio', 'iq_fft'], scopeDefaultSourceId: 'iq_fft' };
        flushSync();
        emitFrame({ startFreq: 7_166_000, endFreq: 7_216_000, sequence: 2 });
      } else {
        authorityHarness.state.current = authority({
          frequencyHz: 7_191_000,
          providerGeneration: change === 'provider' ? 18 : 17,
          receiver: change === 'receiver' ? 1 : 0,
          mode: change === 'mode' ? 'LSB' : 'USB',
          scopeControls: testScopeControls(change === 'scope mode' ? 1 : 0),
        });
        refreshSpectrumAuthority();
        flushSync();
        if (change === 'receiver') {
          authorityHarness.state.current = authority({ frequencyHz: 7_191_000 });
          refreshSpectrumAuthority();
          flushSync();
        }
      }
      expect(wheelAt(spectrum, 100)).toBe(false);
      expect(wheelAt(spectrum, 300)).toBe(false);
      expectFreshNotch(spectrum, 550);
    },
  );

  it('ignores wheel input during drag, resize and split captures', () => {
    const { target, spectrum, waterfall } = plots();
    pointer(spectrum, 'pointerdown', 1, 100);
    expect(wheelAt(spectrum, 0)).toBe(false);
    pointer(window, 'pointercancel', 1, 100);
    expectFreshNotch(spectrum, 250);
    pointer(waterfall.querySelector('.passband-resize-zone')!, 'pointerdown', 2, 100);
    expect(wheelAt(waterfall, 500)).toBe(false);
    pointer(window, 'pointercancel', 2, 100);
    expectFreshNotch(waterfall, 750);
    const separator = target.querySelector('.spectrum-split-separator')!;
    pointer(separator, 'pointerdown', 3, 100);
    expect(wheelAt(spectrum, 1_000)).toBe(false);
    pointer(separator, 'pointercancel', 3, 100);
    expectFreshNotch(spectrum, 1_250);
  });
});

describe('SpectrumPanel component', () => {
  describe.each(['IC-705', 'IC-7300'])('%s pending span requests', (model) => {
    it.each([-1, 1] as const)('accumulates down then %s before either grant', async (second) => {
      runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model });
      const target = mountPanel();
      emitFrame(); await flushWaterfallPaint();
      const control = mockRuntime.scope.spanControl!;
      const view = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view;
      expect(control.spanHz).toBe(100_000);
      control.step(-1); flushSync();
      expect(view()).toEqual({ follow: 'vfo', spanHz: 50_000 });
      control.step(second); flushSync();
      const expected = second === -1 ? 20_000 : 100_000;
      expect(view()).toEqual({ follow: 'vfo', spanHz: expected });
      expect(control.spanHz).toBe(100_000);
      expect(target.querySelector('[title="Change the width of the displayed frequency range"] .toolbar-value')?.textContent).toBe('±50k');
      emitFrame({ startFreq: 14_050_000 - expected / 2, endFreq: 14_050_000 + expected / 2, sequence: 2 });
      expect(control.spanHz).toBe(expected);
    });

    it('steps from the pending absolute zoom view before its grant', async () => {
      runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model });
      const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
      target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync();
      mockRuntime.scope.spanControl!.step(-1); flushSync();
      const request = JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
      expect(request.view).toEqual({ follow: 'vfo', spanHz: 20_000 });
      expect(mockRuntime.scope.spanControl!.spanHz).toBe(100_000);
    });
  });

  // #4565 pre-review item 1. Guards the `radioOwned || frequency === null`
  // term of the confirmed-view effect in SpectrumPanel.svelte: after a span
  // gesture `followSpanHz` is set, and a radio-owned mode (SCROLL-C) must still
  // show the REPORTED window, not a VFO-centred one. The VFO sits 5 kHz off the
  // window centre here, so a VFO-centred view would shift every axis label.
  it.each([2, 1, 3])('keeps the reported window after a span gesture in radio-owned mode %s', async (mode) => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-7610' });
    authorityHarness.state.current = authority({ frequencyHz: 14_055_000, scopeControls: testScopeControls(mode) });
    const target = mountPanel();
    emitFrame({ mode, startFreq: 14_000_000, endFreq: 14_100_000 }); await flushWaterfallPaint();
    mockRuntime.scope.spanControl!.step(-1); flushSync();
    emitFrame({ mode, startFreq: 14_025_000, endFreq: 14_075_000, sequence: 2 }); await flushWaterfallPaint();
    const ticks = [...target.querySelectorAll('.freq-axis .tick')].map((tick) => tick.textContent);
    expect([ticks[0], ticks.at(-1)]).toEqual(['14.025', '14.075']);
    expect(target.querySelector('.scope-hatch')).toBeNull();
  });

  it('labels and steps from granted FIXED edges without a legacy index', async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-7610' });
    const target = mountPanel();
    emitFrame({ mode: 1, startFreq: 14_000_000, endFreq: 14_150_000 }); await flushWaterfallPaint();
    const control = mockRuntime.scope.spanControl!;
    expect(control.spanHz).toBe(150_000);
    expect(target.querySelector('[title="Change the width of the displayed frequency range"] .toolbar-value')?.textContent).toBe('±75k');
    control.step(-1); flushSync();
    const request = JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    expect(request.view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    expect(control.spanHz).toBe(150_000);
  });

  // MOR-4392 (coordinator ruling 2026-11-10): in a fixed-edges scope mode
  // (FIX/S-F) the window is wire-owned — a SPAN step writes nothing to the
  // radio (no mode flip, no span write), so the step is refused outright and
  // the toolbar keys render disabled with the fixed width still displayed.
  it.each([
    ['IC-705', 1], ['IC-7300', 1], ['IC-7610', 3],
  ] as const)('refuses SPAN steps while %s observes fixed scope mode %i', async (model, mode) => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model });
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(mode) });
    const target = mountPanel();
    emitFrame({ mode, startFreq: 14_000_000, endFreq: 14_100_000 }); await flushWaterfallPaint();
    const control = mockRuntime.scope.spanControl!;
    const view = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view;
    expect(view()).toEqual({ follow: 'vfo', spanHz: 100_000 });
    expect(control.spanHz).toBe(100_000);
    control.step(-1); flushSync();
    expect(view()).toEqual({ follow: 'vfo', spanHz: 100_000 });
    control.step(1); flushSync();
    expect(view()).toEqual({ follow: 'vfo', spanHz: 100_000 });
    expect(control.spanHz).toBe(100_000);
    expect(spanArrow(target, '▶').disabled).toBe(true);
    expect(target.querySelector('[title="Change the width of the displayed frequency range"] .toolbar-value')?.textContent).toBe('±50k');
  });

  // MOR-4451: SPAN applies in Center (0) and SCROLL-C (2); only FIX/SCROLL-F
  // refuse it. S-C owns its window but the span write is accepted.
  it.each(['IC-705', 'IC-7300'])('steps SPAN while %s observes SCROLL-C (mode 2)', async (model) => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model });
    // The observed span reading (choice 4 = 100 kHz) names the radio window the frame shows.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(2, 4) });
    const target = mountPanel();
    emitFrame({ mode: 2, startFreq: 14_000_000, endFreq: 14_100_000 }); await flushWaterfallPaint();
    const control = mockRuntime.scope.spanControl!;
    const view = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view;
    expect(view()).toEqual({ follow: 'vfo', spanHz: 100_000 });
    control.step(-1); flushSync();
    expect(view()).toEqual({ follow: 'vfo', spanHz: 50_000 });
    expect(spanArrow(target, '▶').disabled).toBe(false);
  });

  // MOR-4452: at the ±50 kHz preset the server grants the preset's 100 kHz
  // window in SCROLL-C too — the radio's raw sweep extent (±49.25 kHz) never
  // reaches the wire. The frames replayed here are the exact wire documents
  // the real /api/v1/scope journey produced from that trimmed hardware wave
  // (tests/test_scroll_c_span_preset_wire_mor4452.py::
  // test_trimmed_scroll_c_wave_streams_the_span_preset_window, per-profile
  // goldens in tests/fixtures/scope-scroll-c/), so the SPAN readout and the
  // edge legends name the preset, not the trimmed extent.
  it.each(['IC-705', 'IC-7300'])('reads ±50k at the span preset in SCROLL-C on %s (MOR-4452)', async (model) => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model });
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(2, 4) });
    const target = mountPanel();
    const { buffer, expected } = loadScrollCScopeGolden(model === 'IC-705' ? 'ic705' : 'ic7300');
    expect([expected.view_start_hz, expected.view_end_hz]).toEqual([14_000_000, 14_100_000]);
    scopeControllerHarness.stream('hardware').setMode(2);
    harnessChannels.scope ??= makeFakeScopeChannel();
    harnessChannels.scope.fire(new Uint8Array(buffer));
    flushSync();
    await flushWaterfallPaint();
    expect(mockRuntime.scope.spanControl!.spanHz).toBe(100_000);
    expect(target.querySelector('[title="Change the width of the displayed frequency range"] .toolbar-value')?.textContent).toBe('±50k');
    expect(target.querySelector('.span-left')!.textContent).toContain('14.000');
    expect(target.querySelector('.span-right')!.textContent).toContain('14.100');
  });

  it('keeps trace controls absent in an ordinary build', () => {
    const target = mountPanel();
    expect(target.querySelector('[aria-label="Scope render trace"]')).toBeNull();
    expect(traceReceiptSubscriptions).toHaveLength(0);
    expect(traceReceiptCreations).toBe(0);
    emitFrame();
    expect(target.querySelector('[aria-label="Scope render trace"]')).toBeNull();
    expect(traceReceiptSubscriptions).toHaveLength(0);
    expect(traceReceiptCreations).toBe(0);
  });

  it('starts and stops a candidate trace only on explicit clicks without opening a source', () => {
    vi.stubEnv('VITE_SCOPE_TRACE_CANDIDATE', '1');
    const target = mountPanel();
    emitFrame();
    const controls = target.querySelector('[aria-label="Scope render trace"]');
    expect(controls).not.toBeNull();
    const start = [...controls!.querySelectorAll('button')].find((button) => button.textContent === 'Start trace')!;
    expect(start.disabled).toBe(false);
    start.click();
    flushSync();
    expect(traceReceiptSubscriptions).toHaveLength(1);
    expect(controls?.textContent).toContain('recording');
    expect(runtimeHarness.runtime.acquireHardwareScope).toHaveBeenCalledTimes(1);
    const stop = [...controls!.querySelectorAll('button')].find((button) => button.textContent === 'Stop trace')!;
    stop.click();
    flushSync();
    expect(controls?.textContent).toContain('stopped');
    expect(controls?.textContent).toContain('Download trace');
  });

  it('keeps concurrent panel sessions separate and ignores receipts from another source', () => {
    vi.stubEnv('VITE_SCOPE_TRACE_CANDIDATE', '1');
    const observe = vi.spyOn(ScopeRenderTrace.prototype, 'observe');
    const first = mountPanel();
    const second = mountPanel();
    emitFrame();
    for (const panel of [first, second]) {
      (panel.querySelector('[aria-label="Scope render trace"] button') as HTMLButtonElement).click();
    }
    flushSync();
    const subscriptions = traceReceiptSubscriptions.splice(-2);
    expect(subscriptions).toHaveLength(2);
    const frame = Object.freeze({ source: 'radio' as const, sourceId: 'scope', epoch: 1,
      receiver: 0, viewStartHz: 1, viewEndHz: 2, coverageStartHz: 1, coverageEndHz: 2,
      width: 4, pixels: new Uint8Array(4), outOfRange: false, seq: 1, sentAtMs: null });
    const receipt = { kind: 'accepted' as const, frame, token: { source: 'hardware' as const,
      transportEpoch: 1, wireSequence: 1, acceptedSequence: 1 }, callbackAt: performance.now(), acceptedAt: performance.now() };
    subscriptions[0](receipt);
    subscriptions[1](receipt);
    expect(observe).toHaveBeenCalledTimes(2);
    expect(observe.mock.contexts[0]).not.toBe(observe.mock.contexts[1]);
    subscriptions[0]({ ...receipt, token: { ...receipt.token, source: 'audio_fft' } });
    expect(observe).toHaveBeenCalledTimes(2);
  });

  it.each(['source', 'receiver'] as const)('stops a trace when selected %s changes without another frame', (change) => {
    vi.stubEnv('VITE_SCOPE_TRACE_CANDIDATE', '1');
    const target = mountPanel();
    emitFrame();
    const start = target.querySelector<HTMLButtonElement>('[aria-label="Scope render trace"] button')!;
    start.click();
    flushSync();
    expect(target.querySelector('[aria-label="Scope render trace"]')?.textContent).toContain('recording');
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    if (change === 'source') runtimeHarness.state.currentCaps = Object.freeze({ scopeSource: 'audio_fft' });
    else runtimeHarness.state.currentState = Object.freeze({ source: 'test-state', providerGeneration: 17, active: 'SUB' });
    refreshSpectrumAuthority();
    flushSync();
    expect(target.querySelector('[aria-label="Scope render trace"]')?.textContent).toContain('stopped (source_changed)');
    expect(push).not.toHaveBeenCalled();
    // The stopped trace released its receipt subscription and nothing
    // resubscribed without another frame.
    expect(traceReceiptSubscriptions).toHaveLength(0);
    expect(traceReceiptCreations).toBe(1);
  });
  it('runs no panel effect for 100 pixel-only frames and at most once per changed geometry', () => {
    mountPanel(); emitFrame();
    const baseline = new Map(panelEffects.runs);
    expect(baseline.size).toBeGreaterThan(0);
    for (let sequence = 2; sequence <= 101; sequence++) emitFrame({ sequence });
    expect(panelEffects.runs).toEqual(baseline);
    emitFrame({ sequence: 102, startFreq: 13_990_000, endFreq: 14_110_000 });
    const changed = [...panelEffects.runs].map(([id, runs]) => runs - (baseline.get(id) ?? 0));
    const sites = [...panelEffects.runs].map(([id, runs]) => ({ runs: runs - (baseline.get(id) ?? 0), site: panelEffects.origins.get(id) })).filter(({ runs }) => runs > 0);
    console.info('MOR-4270 geometry effect sites', sites);
    expect(changed.reduce((sum, runs) => sum + runs, 0), JSON.stringify(sites)).toBeLessThanOrEqual(1);
    expect(changed.some((runs) => runs === 1)).toBe(true);
    console.info('MOR-4270 SpectrumPanel effects', { registered: baseline.size, pixelOnly: 0, geometryMaximum: Math.max(...changed), geometryTotal: changed.reduce((sum, runs) => sum + runs, 0) });
  });

  it('retires averaging and peak history when only the scope payload width changes', async () => {
    const { SpectrumRenderer: RealRenderer } = await vi.importActual<typeof import('$lib/renderers/spectrum-renderer')>('$lib/renderers/spectrum-renderer');
    const actual = new RealRenderer();
    const expected = new RealRenderer();
    const context = () => ({ ...noopCanvas, setLineDash: noop, lineTo: vi.fn(), moveTo: vi.fn() });
    const painted = context(); const fresh = context();
    const previousObserver = globalThis.ResizeObserver;
    globalThis.ResizeObserver = class {
      constructor(private readonly callback: ResizeObserverCallback) {}
      observe(target: Element) { this.callback([{ target, contentRect: { width: 200, height: 100 } } as ResizeObserverEntry], this as unknown as ResizeObserver); }
      unobserve() {}
      disconnect() {}
    } as typeof ResizeObserver;
    const original = spectrumRendererHarness.render.getMockImplementation()!;
    // Each paint keeps its own calls: the panorama glide decides, by the clock,
    // how often the panel paints and whether the static layers are redrawn.
    const paints: { pixels: Uint8Array; width: number; height: number;
      options: Parameters<typeof actual.render>[4]; lineTo: number[][]; moveTo: number[][] }[] = [];
    spectrumRendererHarness.render.mockImplementation((_ctx, pixels, width, height, options, sweep, sentAtMs) => {
      spectrumRendererHarness.lastOptions = options;
      recordCanvasLayers(painted as unknown as CanvasRenderingContext2D);
      painted.lineTo.mockClear(); painted.moveTo.mockClear();
      actual.render(painted as unknown as CanvasRenderingContext2D, pixels, width, height, options, sweep, sentAtMs);
      paints.push({ pixels, width, height, options: { ...options },
        lineTo: [...painted.lineTo.mock.calls], moveTo: [...painted.moveTo.mock.calls] });
    });
    // A held peak expires after 150 ms: time moves only here, so a slow host
    // cannot expire it and hide history that the wider payload failed to retire.
    let clock = 1_000;
    const nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => clock);
    try {
      mountPanel({ autoFloor: false });
      emitFrame({ pixels: new Uint8Array([80, 80]), sequence: 1, sentAtMs: 1_000 });
      await flushWaterfallPaint();
      expect(paints.at(-1)!.lineTo.some(([x, y]) => x > 5 && x < 190 && y === 0)).toBe(true);
      clock += 40;
      emitFrame({ pixels: new Uint8Array([0, 0]), sequence: 2, sentAtMs: 1_100 });
      await flushWaterfallPaint();
      const fallingStepY = 100 * (1 - Math.sqrt(Math.exp(-100 / 400)));
      expect(paints.at(-1)!.lineTo.some(([x, y]) => x > 5 && x < 190 && Math.abs(y - fallingStepY) < 1e-5)).toBe(true);
      // The peak of frame 1 is still held when the width changes.
      expect(paints.at(-1)!.lineTo.some(([x, y]) => x > 5 && x < 190 && y === 0)).toBe(true);
      const widened = paints.length;
      clock += 40;
      emitFrame({ pixels: new Uint8Array([0, 0, 0, 0]), sequence: 3, sentAtMs: 1_200 });
      await flushWaterfallPaint();
      const before = paints[widened - 1]!, first = paints[widened]!;
      expect(first.pixels).toHaveLength(4);
      // The oracle starts from the static layers the panel's renderer held, so
      // both redraw them for this paint, or neither does.
      recordCanvasLayers(fresh as unknown as CanvasRenderingContext2D);
      expected.render(fresh as unknown as CanvasRenderingContext2D, first.pixels, first.width, first.height, before.options);
      fresh.lineTo.mockClear(); fresh.moveTo.mockClear();
      expected.render(fresh as unknown as CanvasRenderingContext2D, first.pixels, first.width, first.height, first.options);
      expect(first.lineTo).toEqual(fresh.lineTo.mock.calls);
      expect(first.moveTo).toEqual(fresh.moveTo.mock.calls);
    } finally {
      nowSpy.mockRestore();
      spectrumRendererHarness.render.mockImplementation(original);
      globalThis.ResizeObserver = previousObserver;
    }
  });

  it('delivers the central AF payload without a copy; the AF panorama keeps the fixed mapping and has no local REF', async () => {
    runtimeHarness.state.currentCaps = { scopeSource: 'audio_fft' };
    const target = mountPanel();
    expect(target.querySelector('[data-testid="scope-auto-floor-toggle"]')).toBeNull();
    expect(requestWaterfallRefStep(1)).toBe(false);
    const bytes = new Uint8Array(scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null, viewStartHz: 0, viewEndHz: 48_000, pixels: new Uint8Array([1, 2, 40, 160]) }));
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    const update = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
    harnessChannels.scope.fire(bytes); flushSync(); await flushWaterfallPaint();
    const pixels = spectrumRendererHarness.render.mock.calls.at(-1)![1];
    expect(pixels.buffer).toBe(bytes.buffer);
    expect(pixels.byteOffset).toBe(56 + 'audio_fft'.length);
    expect([...pixels]).toEqual([1, 2, 40, 160]);
    expect(push.mock.calls.at(-1)![0]).toBe(pixels);
    expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ autoFloor: false, refLevel: 0, sampleAmplitudeMax: 160 });
    update.mockRestore();
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ sampleOffset: 2, sampleAmplitudeMax: 160, adaptiveLevels: false });
  });

  it('retains default audio follow intent after granted AM geometry and a QSY', async () => {
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(400);
    const height = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(160);
    try {
      runtimeHarness.state.currentCaps = { scopeSource: 'audio_fft', audioFftAvailable: true, capabilities: [] };
      const observed = { observed: true, freshness: 'fresh', availability: 'available', lastObservedMonotonic: 1 };
      const paths = ['main.freqHz', 'main.mode', 'main.filterWidth'];
      runtimeHarness.state.currentState = { providerGeneration: 17, active: 'MAIN',
        main: { freqHz: 14_050_000, mode: 'AM', filterWidth: 6000 },
        fieldStatus: Object.fromEntries(paths.map(path => [path, { ...observed, storePath: path }])) };
      const target = mountPanel();
      const subscription = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
      expect(subscription().view).toEqual({ follow: 'vfo', spanHz: 48000 });
      harnessChannels.scope.fire(new Uint8Array(scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null,
        viewStartHz: 14_026_000, viewEndHz: 14_074_000, pixels: new Uint8Array([0, 80, 160, 0]) })));
      flushSync(); await flushWaterfallPaint();
      expect(subscription().view).toEqual({ follow: 'vfo', spanHz: 48000 });
      expect(spectrumRendererHarness.lastOptions).toMatchObject({ sampleWindow: { start: 0.5, end: 1 } });
      const points = target.querySelector('.audio-outlines polygon')!.getAttribute('points')!.split(' ')
        .map(point => Number(point.split(',')[0]));
      expect(points.slice(0, 2)).toEqual([0, 0]);
      expect(points[3]).toBeCloseTo(50);
      const state = runtimeHarness.state.currentState as ServerState;
      runtimeHarness.state.currentState = { ...state, main: { ...state.main, freqHz: 14_200_000 } };
      flushSync();
      expect(subscription().view).toEqual({ follow: 'vfo', spanHz: 48000 });
    } finally { width.mockRestore(); height.mockRestore(); }
  });

  it.each(['radio', 'iq_fft', 'audio_fft'] as const)('preserves the configured %s default in the mounted panorama among all sources', (scopeDefaultSourceId) => {
    runtimeHarness.state.currentCaps = { scopeSource: null, scopeDefaultSourceId,
      scopeSources: ['radio', 'iq_fft', 'audio_fft'], scope: true, audio: true, audioFftAvailable: true };
    const target = mountPanel();
    const request = JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    expect(request.sourceId).toBe(scopeDefaultSourceId);
    expect(request.receiver).toBe(scopeDefaultSourceId === 'radio' ? 0 : null);
    expect(target.querySelector('.spectrum-panel')!.classList.contains('audio-fft')).toBe(scopeDefaultSourceId === 'audio_fft');
  });

  it.each(audioScopeGoldenNames)('keeps real %s pixels and observed AF coordinates through the actual panel', async (name) => {
    const { buffer, expected } = loadAudioScopeGolden(name);
    runtimeHarness.state.currentCaps = { scopeSource: null, scopeDefaultSourceId: 'audio_fft',
      scopeSources: ['radio', 'iq_fft', 'audio_fft'], audio: true, audioFftAvailable: true, capabilities: [] };
    const observed = { observed: true, freshness: 'fresh', availability: 'available', lastObservedMonotonic: 1 };
    // MOR-5865: the golden was recorded with this filter width observed; the
    // CW window (the pitch ± half the width, plus margin) is derived from it.
    const observedPaths = ['main.freqHz', 'main.mode', 'main.filterWidth', 'cwPitch'];
    runtimeHarness.state.currentState = { providerGeneration: 17, main: { freqHz: expected.audioPassband.tunedHz,
      mode: expected.input.mode, filterWidth: expected.input.filterWidthHz }, cwPitch: expected.input.cwPitchHz,
      fieldStatus: Object.fromEntries(observedPaths.map(path => [path, { ...observed, storePath: path }])) };
    const target = mountPanel();
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    harnessChannels.scope.fire(new Uint8Array(buffer)); flushSync(); await flushWaterfallPaint();
    const span = expected.frame.view_end_hz - expected.frame.view_start_hz;
    const carrier = expected.audioPassband.tunedHz + expected.audioPassband.carrierOffsetHz;
    const sign = expected.audioPassband.sideband === 'lower' ? -1 : 1;
    const afSpan = sign === 1 ? expected.frame.view_end_hz - carrier : carrier - expected.frame.view_start_hz;
    const pixels = spectrumRendererHarness.render.mock.calls.at(-1)![1];
    expect(pixels.buffer).toBe(buffer); expect(push.mock.lastCall?.[0]).toBe(pixels);
    if (expected.input.mode.startsWith('CW')) {
      // MOR-5985: known edges -> passband window (contract change)
      expect(spectrumRendererHarness.lastOptions).toMatchObject({ sampleOffset: 0,
        sampleWindow: { start: sign === 1 ? 0 : 1, end: sign === 1 ? 1 : 0 } });
      expect(spectrumRendererHarness.lastOptions!.spanHz).toBeCloseTo(span);
    } else {
      expect(spectrumRendererHarness.lastOptions).toMatchObject({ spanHz: afSpan, sampleOffset: 0,
        sampleWindow: { start: (carrier - expected.frame.view_start_hz) / span,
          end: (carrier - expected.frame.view_start_hz) / span + sign / span * afSpan } });
    }
    const request = JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    // MOR-5865 (R1): the view is the window the browser derives — the whole
    // audio range of the sideband (Nyquist) for SSB, the CW filter plus an
    // eighth of its width per side for CW — never wider than the audio.
    const requestSpan = expected.input.cwPitchHz === null ? 24000 : expected.input.filterWidthHz * 1.25;
    expect(request.view).toEqual({ follow: 'vfo', spanHz: requestSpan });
  });

  it.each(['CW-U', 'CW-L'])('fills the centre canvas with the 50 Hz %s passband frame', async (mode) => {
    // MOR-5985: known edges -> passband window (contract change)
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(400);
    const height = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(160);
    try {
      runtimeHarness.state.currentCaps = { scopeSource: 'audio_fft', audioFftAvailable: true, capabilities: [] };
      const observed = { observed: true, freshness: 'fresh', availability: 'available', lastObservedMonotonic: 1 };
      const paths = ['main.freqHz', 'main.mode', 'main.filterWidth', 'cwPitch'];
      runtimeHarness.state.currentState = { providerGeneration: 17, active: 'MAIN',
        main: { freqHz: 14_000_000, mode, filterWidth: 50 }, cwPitch: 700,
        fieldStatus: Object.fromEntries(paths.map(path => [path, { ...observed, storePath: path }])) };
      const target = mountPanel();
      harnessChannels.scope.fire(new Uint8Array(scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null,
        viewStartHz: 13_999_969, viewEndHz: 14_000_031, pixels: new Uint8Array([0, 80, 160, 0]) })));
      flushSync(); await flushWaterfallPaint();
      const points = target.querySelector('.audio-outlines polygon')!.getAttribute('points')!.split(' ')
        .map(point => Number(point.split(',')[0]));
      expect(points[0]).toBeCloseTo(400 * 0.1, -1);
      expect(points[3]).toBeCloseTo(400 * 0.9, -1);
      expect(target.textContent).toContain('0.67 kHz');
      expect(target.textContent).toContain('0.73 kHz');
      const clip = target.querySelector<HTMLElement>('[data-testid="centre-audio-trace-clip"]')!.style.clipPath;
      expect(clip).toContain('polygon(');
      const percentages = [...clip.matchAll(/([\d.]+)%/g)].map(match => Number(match[1]));
      expect(percentages[0]).toBeCloseTo(points[0] / 4, 3);
      expect(percentages[6]).toBeCloseTo(points[3] / 4, 3);
      expect(percentages[2]).toBeGreaterThanOrEqual(percentages[0]);
      expect(percentages[4]).toBeLessThanOrEqual(percentages[6]);
    } finally { width.mockRestore(); height.mockRestore(); }
  });

  it.each(['audio-cwu-tone', 'audio-cwl-tone', 'audio-usb-tone', 'audio-lsb-tone'] as const)(
    'draws an outline and clips centre audio only at an observed CW position: %s', async (name) => {
      const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(400);
      const height = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(160);
      try {
        const { buffer, expected } = loadAudioScopeGolden(name);
        runtimeHarness.state.currentCaps = { scopeSource: 'audio_fft', audioFftAvailable: true, capabilities: [] };
        const observed = { observed: true, freshness: 'fresh', availability: 'available', lastObservedMonotonic: 1 };
        const paths = ['main.freqHz', 'main.mode', 'main.filterWidth', 'cwPitch'];
        runtimeHarness.state.currentState = { providerGeneration: 17, active: 'MAIN',
          main: { freqHz: expected.audioPassband.tunedHz, mode: expected.input.mode, filterWidth: expected.input.filterWidthHz },
          cwPitch: expected.input.cwPitchHz,
          fieldStatus: Object.fromEntries(paths.map(path => [path, { ...observed, storePath: path }])) };
        const target = mountPanel();
        harnessChannels.scope.fire(new Uint8Array(buffer)); flushSync(); await flushWaterfallPaint();
        const trace = target.querySelector<HTMLElement>('[data-testid="centre-audio-trace-clip"]')!;
        const waterfall = target.querySelector<HTMLElement>('[data-testid="centre-audio-waterfall-clip"]')!;
        const known = name.includes('cw');
        expect(trace.style.clipPath.startsWith('polygon(')).toBe(known);
        expect(waterfall.style.clipPath.startsWith('polygon(')).toBe(known);
        expect(target.querySelectorAll('.audio-outlines polygon')).toHaveLength(1);
      } finally { width.mockRestore(); height.mockRestore(); }
    },
  );

  it('draws one shifted PBT overlap and clips both centre canvases to it', async () => {
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(400);
    const height = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(160);
    try {
      const { buffer, expected } = loadAudioScopeGolden('audio-cwu-tone');
      runtimeHarness.state.currentCaps = { ...IC7300_STEPPED_CAPABILITIES, scopeSource: 'audio_fft', scopeDefaultSourceId: 'audio_fft', audioFftAvailable: true };
      const observed = { observed: true, freshness: 'fresh', availability: 'available', lastObservedMonotonic: 1 };
      const paths = ['main.freqHz', 'main.mode', 'main.filterWidth', 'main.pbtInner', 'main.pbtOuter', 'main.dataMode', 'cwPitch'];
      runtimeHarness.state.currentState = { providerGeneration: 17, active: 'MAIN',
        main: { freqHz: expected.audioPassband.tunedHz, mode: 'CW', filterWidth: expected.input.filterWidthHz, pbtInner: 200, pbtOuter: 56, dataMode: 0 },
        cwPitch: expected.input.cwPitchHz,
        fieldStatus: Object.fromEntries(paths.map(path => [path, { ...observed, storePath: path }])) };
      const target = mountPanel();
      harnessChannels.scope.fire(new Uint8Array(buffer)); flushSync(); await flushWaterfallPaint();
      expect(target.querySelectorAll('.audio-outlines polygon')).toHaveLength(1);
      expect(target.querySelector<HTMLElement>('[data-testid="centre-audio-trace-clip"]')!.style.clipPath).toContain('polygon(');
      expect(target.querySelector<HTMLElement>('[data-testid="centre-audio-waterfall-clip"]')!.style.clipPath).toContain('polygon(');
    } finally { width.mockRestore(); height.mockRestore(); }
  });

  it.each([1, 3])('keeps IQ View following QSY independently of native radio scope mode %s', async (mode) => {
    runtimeHarness.state.currentCaps = { scopeSource: null, scopeDefaultSourceId: 'iq_fft',
      scopeSources: ['radio', 'iq_fft', 'audio_fft'] };
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(mode) });
    const target = mountPanel();
    harnessChannels.scope.fire(new Uint8Array(scopeWire({ source: 'iq_fft', sourceId: 'iq_fft', receiver: null })));
    flushSync();
    await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions?.scopeMode).toBe(0);
    authorityHarness.state.current = authority({ frequencyHz: 14_150_000, scopeControls: testScopeControls(mode) });
    refreshSpectrumAuthority(); flushSync();
    const request = JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    expect(request.receiver).toBeNull();
    expect(request.view).toEqual({ follow: 'vfo', spanHz: 100_000 });
  });

  it.each([0, 1] as const)('requests the numeric receiver %s from authority', (receiver) => {
    authorityHarness.state.current = authority({ receiver });
    const target = mountPanel();
    emitFrame({ receiver });
    const subscription = JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    expect(subscription.receiver).toBe(receiver);
  });

  it('zooms the effective View repeatedly and updates displayed bounds without new pixels', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel();
    emitFrame();
    await flushWaterfallPaint();
    const zoom = target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!;
    const subscription = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    zoom.click(); flushSync(); await flushWaterfallPaint();
    // MOR-4387: zoom keeps follow mode with the zoomed width — no pinned window.
    expect(subscription().view).toEqual({ follow: 'vfo', spanHz: 50_000 });
    expect(spectrumRendererHarness.lastOptions.spanHz).toBe(50_000);
    zoom.click(); flushSync(); await flushWaterfallPaint();
    expect(subscription().view).toEqual({ follow: 'vfo', spanHz: 25_000 });
    expect(spectrumRendererHarness.lastOptions.spanHz).toBe(25_000);
  });

  it('places the carrier proportionally when a band preset is centered away from the VFO', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.click();
    flushSync(); await flushWaterfallPaint();
    const request = JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    expect(request.view.endHz - request.view.startHz).toBeGreaterThan(100_000);
    expect(spectrumRendererHarness.lastOptions.scopeMode).toBe(1);
    const expectedLeft = (14_050_250 - request.view.startHz) / (request.view.endHz - request.view.startHz) * 100;
    expect(parseFloat(target.querySelector<HTMLElement>('.waterfall-content .tune-line')!.style.left)).toBeCloseTo(expectedLeft);
  });

  it('maps a click through the zoomed View and follows on after a non-drag release', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
    flushSync(); await flushWaterfallPaint();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 90, 150); pointer(spectrum, 'pointerup', 90, 150);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_063_000, 0);
    const request = JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    expect(request.view).toEqual({ follow: 'vfo', spanHz: 50_000 });
  });

  it('keeps follow mode with the zoomed width and re-centres on a later VFO move (MOR-4387)', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
    flushSync(); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 50_000 });
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ spanHz: 50_000 });
    authorityHarness.state.current = authority({ frequencyHz: 14_080_000 });
    refreshSpectrumAuthority(); flushSync(); await flushWaterfallPaint();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 50_000 });
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ spanHz: 50_000, tuneHz: 14_080_000 });
  });

  it('returns a pinned band preset to follow when the confirmed VFO leaves the window (MOR-4387)', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_050_250 });
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.click();
    flushSync(); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    expect(read().view).toEqual({ startHz: 14_000_000, endHz: 14_350_000 });
    authorityHarness.state.current = authority({ frequencyHz: 14_100_000 });
    refreshSpectrumAuthority(); flushSync(); await flushWaterfallPaint();
    expect(read().view).toEqual({ startHz: 14_000_000, endHz: 14_350_000 });
    authorityHarness.state.current = authority({ frequencyHz: 14_500_000 });
    refreshSpectrumAuthority(); flushSync(); await flushWaterfallPaint();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 100_000 });
  });

  it('switches the radio back to CTR when the lit band key returns a pinned preset to follow in a radio-owned window (MOR-4386 review P1)', async () => {
    radio.current = structuredClone(IC7300_STATE);
    expect(setCapabilities(structuredClone(IC7300_CAPABILITIES))).toBe(true);
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    // The radio owns the window (FIX on the IC-7610): the observed readback
    // says so, as the frame does.
    authorityHarness.state.current = authority({ frequencyHz: 14_050_250, scopeControls: testScopeControls(1) });
    const target = mountPanel(); emitFrame({ mode: 1 }); await flushWaterfallPaint();
    const bandKey = () => target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!;
    bandKey().click(); flushSync(); await flushWaterfallPaint();
    expect(bandKey().getAttribute('aria-pressed')).toBe('true');
    // Pressing the lit key again returns the preset to follow: the panel
    // must hand the window back through the existing scope-controls CTR
    // path (the same intent as the out-of-range overlay's CTR button).
    scopeCommandHarness.dispatch.mockClear();
    bandKey().click(); flushSync(); await flushWaterfallPaint();
    expect(scopeCommandHarness.dispatch).toHaveBeenCalledExactlyOnceWith({
      name: 'set_scope_mode', params: { mode: 0 },
    });
    expect(bandKey().getAttribute('aria-pressed')).toBe('false');
    expect(JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view)
      .toEqual({ follow: 'vfo', spanHz: 100_000 });
  });

  it('crops a FIX zoom client-side while the subscription stays a follow view', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    // The radio is in FIX: the observed readback says so, as the frame does.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(1) });
    const target = mountPanel(); emitFrame({ mode: 1 });
    await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
    flushSync(); await flushWaterfallPaint();
    // MOR-4392: the FIX crop never rides the subscription — an absolute view
    // in FIX would make the server rewrite the radio's fixed edges.
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ centerHz: 14_050_250, spanHz: 50_000, sampleSpanHz: 100_000 });
  });

  it('keeps the FIX crop through a stream-mode dropout while the readback still says FIX (MOR-4214)', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(1) });
    refreshSpectrumAuthority();
    const target = mountPanel(); emitFrame({ mode: 1 });
    await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
    flushSync(); await flushWaterfallPaint();
    // The FIX crop is displayed: half the 100 kHz fixed window.
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ spanHz: 50_000, sampleSpanHz: 100_000 });
    // A reconnect drops the stream's context mode (ScopeStream.clearMode)
    // while the OBSERVED radio mode stays FIX. Frames keep flowing with the
    // fixed window, so the dropout is visible only in the mode: with
    // `fixed` keyed on the frame mode the panel read this moment as "back
    // in CENTER", wiped the crop (the MOR-4392 clearing branch) and
    // repainted the follow window from the CENTER zoom's leftover requested
    // width — merge-group run 44770631929 failed exactly there. The new
    // frame below is delivered WITHOUT setMode, as after a reconnect.
    scopeControllerHarness.stream('hardware').clearMode();
    harnessChannels.scope!.fire(encodeScopeWire({ startFreq: 14_000_000, endFreq: 14_100_000 }));
    flushSync(); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ spanHz: 50_000, sampleSpanHz: 100_000 });
    // The readback is the evidence: a genuine CTR return (readback 0)
    // still clears the leftover crop at once (MOR-4392 semantics).
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) });
    scopeControllerHarness.stream('hardware').setMode(0);
    refreshSpectrumAuthority();
    flushSync(); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ spanHz: 100_000 });
  });

  it('hatches the uncovered requested margin of a band preset with a typed reason', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_250 });
    const target = mountPanel();
    // CENTER: a pinned band preset wider than the delivered coverage keeps
    // the hatch for the margin the frames do not cover.
    emitFrame();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.click();
    flushSync(); await flushWaterfallPaint();
    const hatches = target.querySelectorAll<HTMLElement>('.scope-hatch');
    expect(hatches).toHaveLength(1);
    expect(hatches[0]!.title).toBe('View wider than the delivered scope coverage');
    expect(parseFloat(hatches[0]!.style.left)).toBeCloseTo(100 / 350 * 100, 1);
  });

  it('leaves transient-lag columns unhatched when the granted native coverage is as wide as the view (MOR-4451)', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    // The grant carries the truthful native coverage: 100 kHz at the panned
    // position the follow view glides to while the radio lags behind.
    const stream = scopeControllerHarness.stream('hardware');
    feedReply(stream, 'seq0-follow-100k-at-14060-native-equal');
    flushSync();
    // The VFO moves +10 kHz but the radio still delivers the old window.
    authorityHarness.state.current = authority({ frequencyHz: 14_060_000 });
    refreshSpectrumAuthority();
    emitFrame({ startFreq: 14_000_000, endFreq: 14_100_000,
      coverageStartHz: 14_000_000, coverageEndHz: 14_100_000, sequence: 2 });
    await flushWaterfallPaint();
    // The scenario really pans: the displayed view glides to the new VFO.
    await vi.waitFor(() => {
      const gates = JSON.parse(target.querySelector('.spectrum-panel')!
        .getAttribute('data-passband-gates')!) as ScopePassbandDiagnostics;
      expect([gates.viewStartHz, gates.viewEndHz]).toEqual([14_010_000, 14_110_000]);
    }, { timeout: 5_000, interval: 25 });
    // Transient lag is plain background — never a hatch block.
    expect(target.querySelectorAll('.scope-hatch')).toHaveLength(0);
  });

  it('keeps hatching the undeliverable margin when the granted native coverage is narrower (MOR-4451)', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const stream = scopeControllerHarness.stream('hardware');
    feedReply(stream, 'seq0-follow-100k-at-14060-native-narrower');
    flushSync();
    authorityHarness.state.current = authority({ frequencyHz: 14_060_000 });
    refreshSpectrumAuthority();
    emitFrame({ startFreq: 14_000_000, endFreq: 14_100_000,
      coverageStartHz: 14_000_000, coverageEndHz: 14_100_000, sequence: 2 });
    await flushWaterfallPaint();
    await vi.waitFor(() => {
      const gates = JSON.parse(target.querySelector('.spectrum-panel')!
        .getAttribute('data-passband-gates')!) as ScopePassbandDiagnostics;
      expect([gates.viewStartHz, gates.viewEndHz]).toEqual([14_010_000, 14_110_000]);
    }, { timeout: 5_000, interval: 25 });
    const hatches = target.querySelectorAll<HTMLElement>('.scope-hatch');
    expect(hatches).toHaveLength(1);
    expect(hatches[0]!.dataset.reason).toBe('view wider than coverage');
  });

  it('passes no canvas hatch ranges when the native coverage is offset at equal width (MOR-4451)', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    // The grant carries the truthful native coverage: 100 kHz at the panned
    // position while the radio still delivers the old offset window.
    const stream = scopeControllerHarness.stream('hardware');
    feedReply(stream, 'seq0-follow-100k-at-14060-native-equal');
    flushSync();
    authorityHarness.state.current = authority({ frequencyHz: 14_060_000 });
    refreshSpectrumAuthority();
    emitFrame({ startFreq: 14_000_000, endFreq: 14_100_000,
      coverageStartHz: 14_000_000, coverageEndHz: 14_100_000, sequence: 2 });
    await flushWaterfallPaint();
    await vi.waitFor(() => {
      const gates = JSON.parse(target.querySelector('.spectrum-panel')!
        .getAttribute('data-passband-gates')!) as ScopePassbandDiagnostics;
      expect([gates.viewStartHz, gates.viewEndHz]).toEqual([14_010_000, 14_110_000]);
    }, { timeout: 5_000, interval: 25 });
    // Offset but equal width: the DOM stays unhatched AND the canvas gets
    // no ranges — the one decision reaches both consumers.
    expect(target.querySelectorAll('.scope-hatch')).toHaveLength(0);
    expect(spectrumRendererHarness.lastOptions.hatchRanges).toBeNull();
  });

  it('passes the DOM hatch ranges to the canvas when the native coverage is narrower (MOR-4451)', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const stream = scopeControllerHarness.stream('hardware');
    feedReply(stream, 'seq0-follow-100k-at-14060-native-narrower');
    flushSync();
    authorityHarness.state.current = authority({ frequencyHz: 14_060_000 });
    refreshSpectrumAuthority();
    emitFrame({ startFreq: 14_000_000, endFreq: 14_100_000,
      coverageStartHz: 14_000_000, coverageEndHz: 14_100_000, sequence: 2 });
    await flushWaterfallPaint();
    await vi.waitFor(() => {
      const gates = JSON.parse(target.querySelector('.spectrum-panel')!
        .getAttribute('data-passband-gates')!) as ScopePassbandDiagnostics;
      expect([gates.viewStartHz, gates.viewEndHz]).toEqual([14_010_000, 14_110_000]);
    }, { timeout: 5_000, interval: 25 });
    const hatches = target.querySelectorAll<HTMLElement>('.scope-hatch');
    expect(hatches).toHaveLength(1);
    // The canvas ranges ARE the DOM ranges: same normalized fractions.
    const ranges = spectrumRendererHarness.lastOptions.hatchRanges as { start: number; end: number }[];
    expect(ranges).toHaveLength(1);
    expect(ranges[0]!.start * 100).toBeCloseTo(parseFloat(hatches[0]!.style.left), 1);
    expect((ranges[0]!.end - ranges[0]!.start) * 100)
      .toBeCloseTo(parseFloat(hatches[0]!.style.width), 1);
  });

  // ── MOR-4392: ZOOM is a client crop of the requested width ──
  it('crops below the narrowest span preset down to a floor of a few native bins (MOR-4392)', async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-705' });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const zoomIn = target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!;
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    // The floor is a few native bins of the narrowest span choice (475-bin
    // frames): far below any preset, the crop never stalls at a preset.
    const floor = 4 * (Math.min(...spanCapabilities.span_choices_hz) / 475);
    for (let i = 0; i < 14; i++) { zoomIn.click(); flushSync(); }
    await flushWaterfallPaint();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: expect.closeTo(floor, 0) });
    expect(spectrumRendererHarness.lastOptions.spanHz).toBeCloseTo(floor, 0);
    const settled = read();
    zoomIn.click(); flushSync();
    expect(read()).toEqual(settled);
  });

  it('widens the crop up to the widest span preset and stops there (MOR-4392)', async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-705' });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const zoomOut = target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!;
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    const widest = Math.max(...spanCapabilities.span_choices_hz);
    const widths: number[] = [];
    for (let i = 0; i < 8; i++) {
      zoomOut.click(); flushSync();
      const width = read().view.spanHz as number;
      if (widths.at(-1) === width) break;
      widths.push(width);
    }
    expect(widths.at(-1)).toBe(widest);
    for (let i = 1; i < widths.length; i++) expect(widths[i]!).toBeLessThanOrEqual(widths[i - 1]! * 2);
    const settled = read();
    zoomOut.click(); flushSync();
    expect(read()).toEqual(settled);
  });

  // ── MOR-5509 S1 (design 3.10): per-source limits, frame rate and honest levels ──
  const IQ_CAP = { resolution: 'fixed' as const, spanChoicesHz: [], minSpanHz: 1000, maxSpanHz: 2_000_000, maxFps: 20 };
  const RADIO_CAP = { resolution: 'fixed' as const, spanChoicesHz: [...spanCapabilities.span_choices_hz],
    minSpanHz: null, maxSpanHz: null, maxFps: 30 };
  /** Presses a zoom key up to `presses` times and returns the requested follow widths until the key stops changing it. */
  function zoomWidths(target: HTMLElement, button: 'scope-zoom-out' | 'scope-zoom-in', presses: number): number[] {
    const control = target.querySelector<HTMLButtonElement>(`[data-testid="${button}"]`)!;
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view.spanHz as number;
    const widths: number[] = [];
    for (let i = 0; i < presses; i++) {
      control.click(); flushSync();
      const width = read();
      if (widths.at(-1) === width) break;
      widths.push(width);
    }
    return widths;
  }

  it('zooms an IQ source between its own floor and ceiling, past the radio widest preset (MOR-5509 S1)', async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...structuredClone(IC7300_CAPABILITIES), ...spanCapabilities,
      scopeSource: 'sdr', scopeSources: ['radio', 'iq_fft'], scopeDefaultSourceId: 'iq_fft',
      scopeSourceCaps: { radio: RADIO_CAP, iq_fft: IQ_CAP } });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    expect(subscriptionOf(target)).toMatchObject({ sourceId: 'iq_fft', receiver: null, maxFps: IQ_CAP.maxFps });
    expect(zoomWidths(target, 'scope-zoom-out', 8).at(-1)).toBe(IQ_CAP.maxSpanHz);
    expect(Math.max(...spanCapabilities.span_choices_hz)).toBeLessThan(IQ_CAP.maxSpanHz);
    expect(zoomWidths(target, 'scope-zoom-in', 16).at(-1)).toBe(IQ_CAP.minSpanHz);
  });

  it('lets an IQ source zoom past the radio presets on a server that publishes no scope caps (MOR-5509 S1)', async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...structuredClone(IC7300_CAPABILITIES), ...spanCapabilities,
      scopeSource: 'sdr', scopeSources: ['radio', 'iq_fft'], scopeDefaultSourceId: 'iq_fft' });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const widths = zoomWidths(target, 'scope-zoom-out', 6);
    expect(Math.max(...widths)).toBeGreaterThan(Math.max(...spanCapabilities.span_choices_hz));
    // No presets of its own: the floor is a few bins of the 475-bin frame, as for a radio without presets.
    expect(zoomWidths(target, 'scope-zoom-in', 24).at(-1)).toBeCloseTo(4 * 100_000 / 475, 6);
  });

  it('keeps a radio scope at its own preset ends and at the display rate of 20, under its ceiling (MOR-5509 S1)', async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...structuredClone(IC7300_CAPABILITIES), ...spanCapabilities, model: 'IC-705',
      scopeSourceCaps: { radio: RADIO_CAP } });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    // Revision 5: the radio's 30 is a ceiling. Track 1 leaves the radio panorama at 20,
    // so an SDR stage does not scroll its waterfall 1.5 times faster.
    expect(RADIO_CAP.maxFps).toBe(30);
    expect(subscriptionOf(target)).toMatchObject({ sourceId: 'radio', maxFps: 20 });
    expect(zoomWidths(target, 'scope-zoom-out', 8).at(-1)).toBe(Math.max(...spanCapabilities.span_choices_hz));
    expect(zoomWidths(target, 'scope-zoom-in', 20).at(-1)).toBeCloseTo(4 * (Math.min(...spanCapabilities.span_choices_hz) / 475), 6);
  });

  it('asks for the legacy frame rate from a server that publishes no scope caps (MOR-5509 S1)', () => {
    const target = mountPanel();
    expect(subscriptionOf(target).maxFps).toBe(20);
  });

  it('replays the real IQ handler zoom subscription, grant and levels in both renderers (MOR-5509 S1)', async () => {
    const { replay, buffer } = loadIqScopeReplay();
    const caps = validateCapabilities({ ...structuredClone(IC7300_CAPABILITIES), ...replay.capabilities });
    expect(setCapabilities(caps)).toBe(true);
    runtimeHarness.state.currentCaps = caps;
    authorityHarness.state.current = authority({ frequencyHz: replay.tunedHz });
    const target = mountPanel();
    await flushWaterfallPaint();
    const channel = harnessChannels.scope;
    const sent = () => (channel.sendRaw as Mock).mock.calls.map(([message]) => message as Record<string, unknown>)
      .filter(message => message.type === 'subscribe');
    expect(sent()).toEqual([replay.initialSubscribe]);
    channel.fireMessage(replay.initialGrant);
    flushSync();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
    flushSync();
    expect(sent()).toEqual([replay.initialSubscribe, replay.subscribe]);
    for (const message of replay.messages) channel.fireMessage(message);
    flushSync();
    const grant = replay.messages.at(-1)!;
    expect(get(scopeControllerHarness.stream('hardware').granted)).toEqual(grant);
    const update = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
    channel.fire(new Uint8Array(buffer));
    flushSync(); await flushWaterfallPaint();
    expect(scopeControllerHarness.stream('hardware').latest(scopeSlotKey(replay.frame.source_id, replay.frame.receiver))?.levels).toEqual({
      levelMax: replay.frame.levels!.level_max,
      dbFloor: replay.frame.levels!.db_floor,
      dbPerStep: replay.frame.levels!.db_per_step,
    });
    const options = {
      centerHz: (grant.view.startHz + grant.view.endHz) / 2,
      spanHz: grant.view.endHz - grant.view.startHz,
      sampleAmplitudeMax: replay.frame.levels!.level_max,
    };
    expect(spectrumRendererHarness.lastOptions).toMatchObject(options);
    expect(update.mock.calls.at(-1)![0]).toMatchObject(options);
    expect(sent()).toEqual([replay.initialSubscribe, replay.subscribe]);
    update.mockRestore();
  });

  it.each(
    loadScopeLevelsContract().cases.filter(boundary => boundary.accepted && boundary.name.startsWith('level_max=')),
  )('renders the accepted $name with a finite, positive scale', async ({ levels }) => {
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    expect(subscriptionOf(target).sourceId).toBe('radio');
    expect(spectrumRendererHarness.lastOptions.sampleAmplitudeMax).toBe(80);
    const update = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
    harnessChannels.scope.fire(new Uint8Array(scopeWire({ sourceId: 'radio', seq: 2,
      extension: [{ type: 0x01, levels }] })));
    flushSync(); await flushWaterfallPaint();
    const expected = levels.levelMax === 0 ? 1 : levels.levelMax;
    expect(spectrumRendererHarness.lastOptions.sampleAmplitudeMax).toBe(expected);
    expect(update.mock.calls.at(-1)![0].sampleAmplitudeMax).toBe(expected);
    // Frames without a TLV retain the last advertised scale.
    emitFrame({ sequence: 3 }); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.sampleAmplitudeMax).toBe(expected);
    expect(update.mock.calls.at(-1)![0].sampleAmplitudeMax).toBe(expected);
    update.mockRestore();
  });

  function subscriptionOf(target: HTMLElement): { sourceId: string; receiver: number | null; maxFps: number } {
    return JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
  }

  it('emits the complete shared passband diagnostic document', async () => {
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const doc = JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-passband-gates')!) as ScopePassbandDiagnostics;
    const fields: { [K in keyof ScopePassbandDiagnostics]: true } = {
      tuneVisible: true, confirmed: true, freqHz: true, viewStartHz: true, viewEndHz: true,
      inView: true, proportional: true, mode: true, widthHz: true, shiftHz: true,
      tuple: true, tupleState: true, tupleFrameMode: true, tupleReason: true, tupleStale: true, passbandHz: true,
      spanPositive: true, overlay: true,
    };
    expect(Object.keys(doc).sort()).toEqual(Object.keys(fields).sort());
    expect(doc.viewEndHz - doc.viewStartHz).toBe(100_000);
    expect(doc).toMatchObject({ freqHz: 14_050_250, overlay: true, spanPositive: true });
  });

  it('keeps a newer zoom width when the earlier narrow grant arrives late', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    const stream = scopeControllerHarness.stream('hardware');
    feedReply(stream, 'seq0-follow-100k-at-14050');
    flushSync();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click(); flushSync();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    // The hub can reshape the latest intent before the older radio span settles.
    emitFrame({ startFreq: 14_000_000, endFreq: 14_100_000,
      coverageStartHz: 14_025_000, coverageEndHz: 14_075_000, sequence: 2 });
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    feedReply(stream, 'seq2-follow-100k-pending-then-narrower-frame');
    flushSync();
    emitFrame({ startFreq: 14_025_000, endFreq: 14_075_000, sequence: 3 });
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    expect(spectrumRendererHarness.lastOptions.spanHz).toBe(100_000);
  });

  it('zooms from the displayed preset instead of a hidden earlier follow width', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.click(); flushSync();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    const preset = read().view;
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: (preset.endHz - preset.startHz) / 2 });
  });

  it('preserves an absolute preset subscription through a FIX crop and tuning', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.click(); flushSync();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    const preset = read().view;
    // The radio switches to FIX: readback and frame agree.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(1) });
    refreshSpectrumAuthority(); flushSync();
    emitFrame({ mode: 1, startFreq: preset.startHz, endFreq: preset.endHz });
    await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync();
    expect(read().view).toEqual(preset);
    await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.spanHz).toBe((preset.endHz - preset.startHz) / 2);
    authorityHarness.state.current = authority({ frequencyHz: 14_060_000 });
    emitFrame({ mode: 1, startFreq: preset.startHz, endFreq: preset.endHz, sequence: 2 });
    expect(read().view).toEqual(preset);
  });

  it.each(['pending', 'acknowledged'] as const)('does not adopt FIX coverage before mode readback while the command is %s', async (status) => {
    const commands = await import('$lib/stores/commands.svelte');
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click(); flushSync();
    const stream = scopeControllerHarness.stream('hardware');
    feedReply(stream, 'seq1-follow-200k-pending'); flushSync();
    const command: import('$lib/stores/commands.svelte').CommandLifecycle = {
      id: 'scope-mode-race', name: 'set_scope_mode', params: { mode: 1 }, originalEpoch: 1,
      providerGeneration: 17, createdAt: Date.now(), updatedAt: Date.now(), timeoutMs: 10_000, status,
    };
    const spy = vi.spyOn(commands, 'getCommandLifecycles').mockReturnValue([command]);
    try {
      // Native FIX pixels can precede the control readback. The follow
      // request still wraps them in its previously requested 200k view.
      emitFrame({ startFreq: 13_950_000, endFreq: 14_150_000,
        coverageStartHz: 14_000_000, coverageEndHz: 14_100_000, sequence: 2 });
      expect(read().view).toEqual({ follow: 'vfo', spanHz: 200_000 });
    } finally { spy.mockRestore(); }
  });

  // MOR-4532 replaced the MOR-4451 readback adoption: once a grant settles
  // the follow request, the frame geometry is the shown width (the server
  // clips a follow frame to a narrower native); the subscription keeps the
  // requested width. The span readback neither adopts nor gates anything.
  it('keeps the requested width on delayed partially intersecting frames and shows only a narrowed settled geometry (MOR-4451)', async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-705' });
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(0, 5) });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click(); flushSync();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 200_000 });
    // The grant settles the 200 kHz request; its frame carries that window.
    const stream = scopeControllerHarness.stream('hardware');
    feedReply(stream, 'seq1-follow-200k-settled');
    flushSync();
    emitFrame({ startFreq: 13_950_000, endFreq: 14_150_000, sequence: 2 }); flushSync();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 200_000 });
    const subscribes = () => (harnessChannels.scope.sendRaw as unknown as Mock).mock.calls
      .map(([message]) => message as { type?: unknown })
      .filter((message) => message?.type === 'subscribe');
    const sentBefore = subscribes().length;
    expect(sentBefore).toBeGreaterThan(0);
    // Delayed pixels cover only the left three quarters of the 200 kHz view
    // (the view itself unchanged): the width stays, no subscription goes out,
    // and the transient margin stays unhatched.
    emitFrame({ startFreq: 13_950_000, endFreq: 14_150_000,
      coverageStartHz: 13_950_000, coverageEndHz: 14_100_000, sequence: 3 }); flushSync();
    await flushWaterfallPaint();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 200_000 });
    expect(subscribes()).toHaveLength(sentBefore);
    expect(target.querySelectorAll('.scope-hatch')).toHaveLength(0);
    // A genuine narrowing (front panel / RigDeck): the server clips the follow
    // frame to the radio's 100 kHz window, which becomes the shown width.
    emitFrame({ startFreq: 14_000_000, endFreq: 14_100_000, sequence: 4 }); flushSync();
    await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.spanHz).toBe(100_000);
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 200_000 });
    expect(subscribes()).toHaveLength(sentBefore);
  });

  const zoomedTo400k = async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-705' });
    // Observed span index 6 names the 500 kHz published view width.
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(0, 6) });
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    // Two ZOOM− steps from the 100 kHz default follow width: 400 kHz, a crop
    // of the radio's 500 kHz window.
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click(); flushSync();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click(); flushSync();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 400_000 });
    const stream = scopeControllerHarness.stream('hardware');
    feedReply(stream, 'seq2-follow-400k-settled');
    flushSync();
    emitFrame({ startFreq: 13_850_000, endFreq: 14_250_000,
      coverageStartHz: 13_850_000, coverageEndHz: 14_250_000, sequence: 2 }); flushSync();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 400_000 });
    const subscribes = () => (harnessChannels.scope.sendRaw as unknown as Mock).mock.calls
      .map(([message]) => message as { type?: unknown })
      .filter((message) => message?.type === 'subscribe');
    const narrowReadback = () => {
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(0, 5) });
      refreshSpectrumAuthority(); flushSync();
    };
    const clippedFrame = (sequence: number) => {
      emitFrame({ startFreq: 13_950_000, endFreq: 14_150_000,
        coverageStartHz: 13_950_000, coverageEndHz: 14_150_000, sequence }); flushSync();
    };
    return { target, read, subscribes, narrowReadback, clippedFrame };
  };

  it.each(['readback-first', 'frames-first'] as const)('shows a zoomed follow narrowing from the settled frames when the %s leg arrives first (MOR-4451)', async (order) => {
    const { target, read, subscribes, narrowReadback, clippedFrame } = await zoomedTo400k();
    const sentBefore = subscribes().length;
    if (order === 'readback-first') {
      // The readback narrows 500 → 200 kHz while the frames still carry the
      // 400 kHz view: the readback alone changes nothing.
      narrowReadback();
      expect(read().view).toEqual({ follow: 'vfo', spanHz: 400_000 });
      expect(subscribes()).toHaveLength(sentBefore);
      clippedFrame(3);
    } else {
      // The clipped 200 kHz frames arrive first: they are the width at once;
      // the readback arriving next changes nothing.
      clippedFrame(3); await flushWaterfallPaint();
      expect(spectrumRendererHarness.lastOptions.spanHz).toBe(200_000);
      narrowReadback();
    }
    clippedFrame(4);
    await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.spanHz).toBe(200_000);
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 400_000 });
    expect(subscribes()).toHaveLength(sentBefore);
    expect(target.querySelectorAll('.scope-hatch')).toHaveLength(0);
    // The panel's hatch decision reaches the canvas with no ranges: the
    // adopted view is fully covered, so nothing hatches anywhere.
    expect(spectrumRendererHarness.lastOptions.hatchRanges).toBeNull();
  });

  it.each(['readback-first', 'frames-first'] as const)(
    'shows a zoomed follow narrowing without committing an intermediate hatch (%s, MOR-4451)', async (order) => {
    const { target, read, narrowReadback, clippedFrame } = await zoomedTo400k();
    // Watch both legs land: no .scope-hatch node may be committed in between
    // (a render-before-effect width commits the hatch first and removes it in
    // the next commit — two DOM commits the rAF sampler can paint between).
    const hatchAdds: Element[] = [];
    const observer = new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) {
          if (!(node instanceof Element)) continue;
          if (node.classList.contains('scope-hatch')) hatchAdds.push(node);
          for (const el of node.querySelectorAll('.scope-hatch')) hatchAdds.push(el);
        }
      }
    });
    observer.observe(target, { childList: true, subtree: true });
    if (order === 'readback-first') { narrowReadback(); await flushWaterfallPaint(); clippedFrame(3); }
    else { clippedFrame(3); await flushWaterfallPaint(); narrowReadback(); }
    await flushWaterfallPaint();
    observer.disconnect();
    expect(spectrumRendererHarness.lastOptions.spanHz).toBe(200_000);
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 400_000 });
    expect(hatchAdds).toEqual([]);
    clippedFrame(4);
    await flushWaterfallPaint();
    expect(target.querySelectorAll('.scope-hatch')).toHaveLength(0);
    expect(spectrumRendererHarness.lastOptions.hatchRanges).toBeNull();
  });

  it('hatches a genuinely narrower observed native even when the grant coverage is as wide as the view (MOR-4451)', async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-705' });
    // Observed span index 3 names the 50 kHz published view width: the
    // radio delivers a 50 kHz window. The follow width zooms out to 100 kHz
    // while the grant below still carries the old 100 kHz coverage, so only
    // the observed span can hatch the undelivered margins.
    // The frames below are CENTER frames (mode 0), so the readback says
    // CENTER too (mode 0, span index 3).
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(0, 3) });
    const target = mountPanel();
    emitFrame({ startFreq: 14_025_000, endFreq: 14_075_000 }); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click(); flushSync();
    const stream = scopeControllerHarness.stream('hardware');
    feedReply(stream, 'seq1-follow-100k-pending');
    flushSync();
    emitFrame({ startFreq: 14_025_000, endFreq: 14_075_000, sequence: 2 });
    flushSync(); await flushWaterfallPaint();
    const hatches = target.querySelectorAll<HTMLElement>('.scope-hatch');
    expect(hatches).toHaveLength(2);
    expect(hatches[0]!.dataset.reason).toBe('view wider than coverage');
    expect(hatches[1]!.dataset.reason).toBe('view wider than coverage');
  });

  // MOR-4532: the follow width is a REQUEST. While the newest request is not
  // settled by a grant (its requestSeq), the display and the SPAN step base
  // come from the request; once a grant settles it, from the frame geometry.
  // "Settled" comes only from the grant — never from scopeControls.span or
  // from widths.
  describe('MOR-4532 follow width is a request until a grant settles it', () => {
    const view = (target: HTMLElement) => JSON.parse(target.querySelector('.spectrum-panel')!
      .getAttribute('data-scope-subscription')!) as { view: { follow?: 'vfo'; spanHz?: number }; requestSeq?: number };
    const subscribes = () => (harnessChannels.scope.sendRaw as unknown as Mock).mock.calls
      .map(([message]) => message as { type?: unknown; view?: { spanHz?: number }; requestSeq?: number })
      .filter((message) => message?.type === 'subscribe');
    // The real handler's grant for the subscription the client sent last; it
    // echoes the client's own requestSeq (PR-A wire contract).
    const grant = (name: string) => {
      feedReply(scopeControllerHarness.stream('hardware'), name);
      flushSync();
    };
    const window = (widthHz: number, mode: number, sequence: number) => emitFrame({
      mode, startFreq: 14_050_000 - widthHz / 2, endFreq: 14_050_000 + widthHz / 2, sequence });
    const mountAt = async (mode: number, widthHz: number) => {
      runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-705' });
      const span = (spanCapabilities.span_choices_hz as number[]).indexOf(widthHz);
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(mode, span) });
      const target = mountPanel();
      window(widthHz, mode, 1); await flushWaterfallPaint();
      return target;
    };

    it('row 1+5: an external narrowing of a settled wide request is the shown width; the subscription keeps the request', async () => {
      const target = await mountAt(0, 100_000);
      const control = mockRuntime.scope.spanControl!;
      control.step(1); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 200_000 });
      grant('seq1-follow-200k-settled');
      window(200_000, 0, 2);
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(0, 5) });
      refreshSpectrumAuthority(); flushSync(); await flushWaterfallPaint();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 200_000 });
      const sentBefore = subscribes().length;
      // Front panel: the radio narrows to 50 kHz; its frames are clipped to
      // it. The span readback has not caught up (still 200 kHz): the width
      // must come from the frame geometry, not from the readback.
      window(50_000, 0, 3); window(50_000, 0, 4); await flushWaterfallPaint();
      expect(spectrumRendererHarness.lastOptions.spanHz).toBe(50_000);
      expect(target.querySelectorAll('.scope-hatch')).toHaveLength(0);
      // Row 5: frames never change the subscription (adviser decision b):
      // it keeps the requested width and nothing is sent.
      window(50_000, 0, 5); window(50_000, 0, 6);
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 200_000 });
      expect(subscribes()).toHaveLength(sentBefore);
      control.step(-1); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 20_000 });
    });

    it.each([0, 2])('row 2: two steps before the first grant are two steps in mode %i', async (mode) => {
      const target = await mountAt(mode, 100_000);
      const control = mockRuntime.scope.spanControl!;
      control.step(-1); flushSync();
      control.step(-1); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 20_000 });
    });

    it.each([0, 2])('row 3: five fast steps accumulate before the first answer in mode %i', async (mode) => {
      const target = await mountAt(mode, 1_000_000);
      const control = mockRuntime.scope.spanControl!;
      const sentBefore = subscribes().length;
      for (let press = 0; press < 5; press++) { control.step(-1); flushSync(); }
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 20_000 });
      // Every follow-width change carries a new, higher requestSeq.
      const seqs = subscribes().slice(sentBefore).map((message) => message.requestSeq!);
      expect(seqs).toHaveLength(5);
      for (let i = 1; i < seqs.length; i++) expect(seqs[i]!).toBeGreaterThan(seqs[i - 1]!);
    });

    it.each([0, 2])('row 4: an old-width frame before the grant does not cancel the request in mode %i', async (mode) => {
      const target = await mountAt(mode, 100_000);
      const control = mockRuntime.scope.spanControl!;
      control.step(1); flushSync();
      grant('seq1-follow-200k-pending');
      window(100_000, mode, 2); window(100_000, mode, 3); await flushWaterfallPaint();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 200_000 });
      if (mode === 0) expect(spectrumRendererHarness.lastOptions.spanHz).toBe(200_000);
      control.step(1); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 500_000 });
    });

    it.each([[0, 3], [0, 4], [0, 5], [0, 6], [2, 3], [2, 4], [2, 5], [2, 6]])(
      'row 6: in mode %i a scopeControls.span update (index %i) while pending does not end the request', async (mode, span) => {
      const target = await mountAt(mode, 100_000);
      const control = mockRuntime.scope.spanControl!;
      control.step(1); flushSync();
      grant('seq1-follow-200k-pending');
      window(100_000, mode, 2); await flushWaterfallPaint();
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(mode, span) });
      refreshSpectrumAuthority(); flushSync();
      window(100_000, mode, 3); await flushWaterfallPaint();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 200_000 });
      control.step(1); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 500_000 });
    });

    // Adviser decision (b): the follow width in a subscription changes ONLY
    // on a user action; settled changes the display and the step base only.
    const settledAt200k = async () => {
      const target = await mountAt(0, 100_000);
      mockRuntime.scope.spanControl!.step(1); flushSync();
      grant('seq1-follow-200k-settled');
      window(200_000, 0, 2); await flushWaterfallPaint();
      return target;
    };

    it('external narrowing then a resize: the re-sent subscription keeps the requested width and seq, the display stays 50k', async () => {
      const callbacks: Array<() => void> = [];
      let boxWidth = 200;
      vi.stubGlobal('ResizeObserver', class {
        constructor(private readonly callback: ResizeObserverCallback) {}
        observe(target: Element) {
          const fire = () => this.callback([{ target, contentRect: { width: boxWidth, height: 100 } } as ResizeObserverEntry],
            this as unknown as ResizeObserver);
          callbacks.push(fire); fire();
        }
        unobserve() {}
        disconnect() {}
      });
      try {
        const target = await settledAt200k();
        const requested = view(target);
        expect(requested.view).toEqual({ follow: 'vfo', spanHz: 200_000 });
        window(50_000, 0, 3); window(50_000, 0, 4); await flushWaterfallPaint();
        const sentBefore = subscribes().length;
        boxWidth = 320;
        for (const fire of callbacks) fire();
        flushSync(); window(50_000, 0, 5); await flushWaterfallPaint();
        const resent = subscribes().slice(sentBefore);
        expect(resent.length).toBeGreaterThan(0);
        for (const message of resent) {
          expect(message.view).toEqual({ follow: 'vfo', spanHz: 200_000 });
          expect(message.requestSeq).toBe(requested.requestSeq);
        }
        expect(spectrumRendererHarness.lastOptions.spanHz).toBe(50_000);
      } finally {
        vi.unstubAllGlobals();
      }
    });

    it('reconnect: the re-sent subscription is seq 0 with the last requested width, and the display follows the radio', async () => {
      const target = await settledAt200k();
      expect(view(target).requestSeq).toBeGreaterThan(0);
      const channel = harnessChannels.scope;
      channel.disconnect(); flushSync();
      const sentBefore = subscribes().length;
      channel.connect(); flushSync();
      const resent = subscribes().slice(sentBefore);
      expect(resent.length).toBeGreaterThan(0);
      for (const message of resent) {
        expect(message.requestSeq).toBe(0);
        expect(message.view).toEqual({ follow: 'vfo', spanHz: 200_000 });
      }
      // The radio sits on an externally set 50 kHz window: the display follows it.
      window(50_000, 0, 3); window(50_000, 0, 4); await flushWaterfallPaint();
      expect(spectrumRendererHarness.lastOptions.spanHz).toBe(50_000);
      expect(view(target)).toMatchObject({ view: { follow: 'vfo', spanHz: 200_000 }, requestSeq: 0 });
      // The next user step is request 1 of the new connection, from the radio's window.
      mockRuntime.scope.spanControl!.step(-1); flushSync();
      expect(view(target)).toMatchObject({ view: { follow: 'vfo', spanHz: 20_000 }, requestSeq: 1 });
    });

    it('one stale old-width frame right after the settle shows for one frame and leaves the subscription unchanged', async () => {
      const target = await mountAt(0, 100_000);
      mockRuntime.scope.spanControl!.step(1); flushSync();
      const requested = view(target);
      grant('seq1-follow-200k-settled');
      const sentBefore = subscribes().length;
      window(100_000, 0, 2); await flushWaterfallPaint();
      expect(view(target)).toEqual(requested);
      window(200_000, 0, 3); await flushWaterfallPaint();
      expect(view(target)).toEqual(requested);
      expect(spectrumRendererHarness.lastOptions.spanHz).toBe(200_000);
      expect(subscribes()).toHaveLength(sentBefore);
    });

    it.each([0, 2, 1])('no frame width ever reaches the subscription without a user action (mode %i)', async (mode) => {
      const target = await mountAt(mode === 1 ? 0 : mode, 100_000);
      if (mode !== 1) { mockRuntime.scope.spanControl!.step(1); flushSync(); }
      const requested = view(target);
      const sentBefore = subscribes().length;
      // Every frame shape a radio can stream, pending and settled: old and
      // new widths, an external narrowing and widening, partial coverage,
      // an out-of-range frame and a mode change to FIX. Without a step the
      // subscription is request 0, which the handler always grants settled.
      grant(mode === 1 ? 'seq0-follow-100k-at-14050' : 'seq1-follow-200k-pending');
      window(100_000, mode, 2); window(50_000, mode, 3);
      grant(mode === 1 ? 'seq0-follow-100k-at-14050' : 'seq1-follow-200k-settled');
      let sequence = 4;
      for (const widthHz of [200_000, 100_000, 50_000, 500_000, 20_000]) window(widthHz, mode, sequence++);
      emitFrame({ mode, startFreq: 14_000_000, endFreq: 14_100_000,
        coverageStartHz: 14_000_000, coverageEndHz: 14_060_000, sequence: sequence++ });
      emitFrame({ mode, outOfRange: true, pixels: null, sequence: sequence++ });
      window(150_000, 1, sequence++); window(150_000, mode, sequence++);
      await flushWaterfallPaint();
      expect(view(target)).toEqual(requested);
      expect(subscribes().slice(sentBefore).every((message) => message.view?.spanHz === requested.view.spanHz
        && message.requestSeq === requested.requestSeq)).toBe(true);
    });

    it('a remounted panel on the same scope connection continues the request numbers', async () => {
      await mountAt(0, 100_000);
      mockRuntime.scope.spanControl!.step(-1); flushSync();
      mockRuntime.scope.spanControl!.step(-1); flushSync();
      const before = subscribes().at(-1)!.requestSeq!;
      expect(before).toBeGreaterThan(1);
      // A presentation switch: the panel is destroyed and mounted again while
      // the App's swap bridge holds the scope lease, so the socket stays.
      const epoch = harnessChannels.scope.sessionEpoch;
      harnessLeases.push(mockRuntime.acquireHardwareScope());
      await unmount(components.pop()!); flushSync();
      const target = mountPanel(); window(20_000, 0, 5); await flushWaterfallPaint();
      expect(harnessChannels.scope.sessionEpoch).toBe(epoch);
      mockRuntime.scope.spanControl!.step(1); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 50_000 });
      expect(view(target).requestSeq).toBeGreaterThan(before);
      expect(subscribes().at(-1)!.requestSeq).toBeGreaterThan(before);
    });

    it('ZOOM after an external narrowing of a settled request zooms from the shown window', async () => {
      const target = await settledAt200k();
      window(50_000, 0, 3); window(50_000, 0, 4); await flushWaterfallPaint();
      expect(spectrumRendererHarness.lastOptions.spanHz).toBe(50_000);
      target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 25_000 });
      // Pending: the next ZOOM− expands from the request just made.
      target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click(); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 50_000 });
    });

    it('ZOOM− after an external narrowing of a settled widest request expands from the shown window', async () => {
      const target = await mountAt(0, 100_000);
      for (let press = 0; press < 3; press++) { mockRuntime.scope.spanControl!.step(1); flushSync(); }
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 1_000_000 });
      grant('seq3-follow-1000k-settled');
      window(1_000_000, 0, 2); window(50_000, 0, 3); window(50_000, 0, 4); await flushWaterfallPaint();
      target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click(); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    });

    it('MOR-4534: MAIN→SUB→MAIN while MAIN\'s request is TX-deferred keeps MAIN pending (settlement per target)', async () => {
      const target = await mountAt(0, 100_000);
      const control = mockRuntime.scope.spanControl!;
      control.step(1); flushSync();
      expect(view(target)).toMatchObject({ view: { follow: 'vfo', spanHz: 200_000 }, requestSeq: 1 });
      // MAIN's span write is deferred (TX): the handler answers pending.
      grant('ic7610-main-seq1-follow-200k-pending');
      // SUB: the same request re-sent on receiver 1 settles there.
      authorityHarness.state.current = authority({ receiver: 1, frequencyHz: 14_050_000,
        scopeControls: testScopeControls(0, (spanCapabilities.span_choices_hz as number[]).indexOf(100_000)) });
      refreshSpectrumAuthority(); flushSync();
      grant('ic7610-sub-seq1-follow-200k-settled');
      emitFrame({ receiver: 1, mode: 0, startFreq: 13_950_000, endFreq: 14_150_000, sequence: 2 });
      await flushWaterfallPaint();
      // Back on MAIN: still pending, its frames still the old 100 kHz window.
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000,
        scopeControls: testScopeControls(0, (spanCapabilities.span_choices_hz as number[]).indexOf(100_000)) });
      refreshSpectrumAuthority(); flushSync();
      grant('ic7610-main-seq1-follow-200k-pending');
      window(100_000, 0, 3); window(100_000, 0, 4); await flushWaterfallPaint();
      expect(spectrumRendererHarness.lastOptions.spanHz).toBe(200_000);
      control.step(1); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 500_000 });
    });

    it('settles only on the grant: a settled grant then a frame makes the geometry the step base', async () => {
      const target = await mountAt(0, 100_000);
      const control = mockRuntime.scope.spanControl!;
      control.step(1); flushSync();
      // The radio refused the 200 kHz request: the grant settles it and the
      // frames keep the old 100 kHz window, which is now the width.
      grant('seq1-follow-200k-refused');
      window(100_000, 0, 2); await flushWaterfallPaint();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 200_000 });
      expect(spectrumRendererHarness.lastOptions.spanHz).toBe(100_000);
      control.step(-1); flushSync();
      expect(view(target).view).toEqual({ follow: 'vfo', spanHz: 50_000 });
    });
  });

  it('keeps the fixed window for the FIX marker and passband after a CENTER zoom (MOR-4392)', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_025_000, mode: 'LSB', filterWidthHz: 3_000,
      filterWidthDisplay: { state: 'known', hz: 3_000, stale: false } });
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-705' });
    const target = mountPanel();
    emitFrame(); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync();
    // The 50 kHz requested width left over from the CENTER zoom must not
    // leak into FIX: marker, passband and viewport use the fixed window.
    // The radio then moves to FIX: the readback follows, then the frame.
    authorityHarness.state.current = authority({ frequencyHz: 14_025_000, mode: 'LSB', filterWidthHz: 3_000,
      filterWidthDisplay: { state: 'known', hz: 3_000, stale: false }, scopeControls: testScopeControls(1) });
    refreshSpectrumAuthority(); flushSync();
    emitFrame({ mode: 1 }); flushSync(); await flushWaterfallPaint();
    expect(target.querySelector<HTMLElement>('.waterfall-content .tune-line')!.style.left).toBe('25%');
    expect(spectrumRendererHarness.lastOptions).toMatchObject({
      spanHz: 100_000, tuneHz: 14_025_000, scopeMode: 1, panoramaShiftHz: 0 });
    // The passband-geometry mock projects symmetrically as passbandHz/100
    // around the carrier percent; the real LSB left-of-carrier geometry is
    // pinned by the panorama-zoom-fix E2E on the real module.
    const overlay = target.querySelector<HTMLElement>('.waterfall-content .passband-overlay')!;
    expect(overlay.style.left).toBe('10%');
    expect(overlay.style.width).toBe('30%');
  });

  it('floors repeated FIX ZOOM+ at a few bins and lets ZOOM− widen with no radio write (MOR-4451)', async () => {
    runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES, ...spanCapabilities, model: 'IC-705' });
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(1) });
    const target = mountPanel();
    emitFrame({ mode: 1 }); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    const subscribes = () => (harnessChannels.scope.sendRaw as unknown as Mock).mock.calls
      .map(([message]) => message as { type?: unknown })
      .filter((message) => message?.type === 'subscribe');
    // The floor is a few native bins of the narrowest span choice (475-bin
    // frames) — far below any preset, the crop never stalls at a preset.
    const floor = 4 * (Math.min(...spanCapabilities.span_choices_hz) / 475);
    const zoomIn = target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!;
    const zoomOut = target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!;
    scopeCommandHarness.dispatch.mockClear();
    const subBefore = JSON.stringify(read());
    const sentBefore = subscribes().length;
    for (let i = 0; i < 24; i++) { zoomIn.click(); flushSync(); }
    await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.spanHz).toBeCloseTo(floor, 1);
    // The floor is an exact no-op: another ZOOM+ changes nothing at all —
    // no narrower crop, no subscription, no radio write.
    zoomIn.click(); flushSync(); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.spanHz).toBeCloseTo(floor, 1);
    expect(JSON.stringify(read())).toBe(subBefore);
    expect(subscribes()).toHaveLength(sentBefore);
    expect(scopeCommandHarness.dispatch).not.toHaveBeenCalled();
    // ZOOM− still widens afterwards — client-side only, still no radio write.
    zoomOut.click(); flushSync(); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.spanHz).toBeCloseTo(2 * floor, 1);
    expect(JSON.stringify(read())).toBe(subBefore);
    expect(subscribes()).toHaveLength(sentBefore);
    expect(scopeCommandHarness.dispatch).not.toHaveBeenCalled();
  });

  it('explains a ZOOM− no-op at the fixed edges and offers one-tap CTR (MOR-4387 owner b4)', async () => {
    radio.current = structuredClone(IC7300_STATE);
    expect(setCapabilities(structuredClone(IC7300_CAPABILITIES))).toBe(true);
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(1) });
    const target = mountPanel();
    emitFrame({ mode: 1 }); await flushWaterfallPaint();
    expect(target.querySelector('[data-testid="zoom-fixed-hint"]')).toBeNull();
    // ZOOM− at the fixed edges is a no-op (the window is wire-owned in
    // FIX): the panel says why and offers the one-tap CTR return.
    scopeCommandHarness.dispatch.mockClear();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click();
    flushSync();
    const hint = target.querySelector<HTMLElement>('[data-testid="zoom-fixed-hint"]');
    expect(hint).not.toBeNull();
    expect(hint!.textContent).toContain('SPAN works in CTR');
    expect(scopeCommandHarness.dispatch).not.toHaveBeenCalled();
    hint!.querySelector<HTMLButtonElement>('[data-testid="zoom-fixed-ctr"]')!.click();
    flushSync();
    expect(scopeCommandHarness.dispatch).toHaveBeenCalledExactlyOnceWith({
      name: 'set_scope_mode', params: { mode: 0 },
    });
    expect(target.querySelector('[data-testid="zoom-fixed-hint"]')).toBeNull();
  });

  it.each([
    [14_010_000, 14_025_000], [14_060_000, 14_060_000], [14_090_000, 14_075_000],
  ])('centres a FIX zoom on VFO %i clamped to fixed edges (MOR-4387)', async (hz, center) => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: hz, scopeControls: testScopeControls(1) });
    const target = mountPanel(); emitFrame({ mode: 1 }); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
    flushSync(); await flushWaterfallPaint();
    const options = spectrumRendererHarness.lastOptions;
    expect(options.spanHz).toBe(50_000);
    expect(options.centerHz).toBe(center);
  });

  it('follows confirmed, burst and pending VFO positions with one bounded FIX crop (MOR-4387)', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(1) });
    const target = mountPanel(); emitFrame({ mode: 1 }); await flushWaterfallPaint();
    const subscription = () => target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription');
    const initial = subscription();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
    flushSync(); await flushWaterfallPaint();
    const check = async (center: number) => {
      refreshSpectrumAuthority(); flushSync(); await flushWaterfallPaint();
      const options = spectrumRendererHarness.lastOptions;
      expect(options.spanHz).toBe(50_000);
      expect(options.centerHz).toBe(center);
      expect(subscription()).toBe(initial);
    };
    for (const [hz, center] of [[14_010_000, 14_025_000], [14_060_000, 14_060_000], [14_090_000, 14_075_000]]) {
      authorityHarness.state.current = authority({ frequencyHz: hz, scopeControls: testScopeControls(1) });
      await check(center!);
    }
    setTuningBurstFrequency(0, 14_030_000); await check(14_030_000);
    setPendingFrequency(0, 14_040_000); await check(14_030_000);
    authorityHarness.state.current = authority({ frequencyHz: 14_035_000, scopeControls: testScopeControls(1) });
    await check(14_030_000);
    setTuningBurstFrequency(0, null); await check(14_040_000);
    setPendingFrequency(0, null); await check(14_035_000);
    authorityHarness.state.current = authority({ frequencyHz: 14_035_000, scopeControls: testScopeControls(0) });
    refreshSpectrumAuthority();
    emitFrame({ mode: 0 }); flushSync(); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.spanHz).toBe(100_000);
  });

  it.each([[14_010_000, 100, 40, 14_025_000], [14_090_000, 100, 160, 14_075_000]])(
    'centres a FIX drag after leaving the clamp at VFO %i', async (hz, from, to, center) => {
      runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
      authorityHarness.state.current = authority({ frequencyHz: hz, scopeControls: testScopeControls(1) });
      const target = mountPanel(); emitFrame({ mode: 1 }); await flushWaterfallPaint();
      target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
      flushSync(); await flushWaterfallPaint();
      const surface = target.querySelector<HTMLElement>('.waterfall-content')!;
      rect(surface);
      pointer(surface, 'pointerdown', 71, from!);
      pointer(window, 'pointermove', 71, to!);
      flushSync(); await flushWaterfallPaint();
      expect(spectrumRendererHarness.lastOptions.centerHz).toBe(center);
      pointer(window, 'pointerup', 71, to!);
    },
  );

  it('clips a FIX zoom-out to the fixed window instead of hatching beyond it (MOR-4392)', async () => {
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(1) });
    const target = mountPanel();
    emitFrame({ mode: 1 }); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!);
    // The displayed window is the fixed window or a crop inside it: zooming
    // out past the fixed edges is a no-op, never a hatched wider view.
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click();
    flushSync(); await flushWaterfallPaint();
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    expect(target.querySelectorAll('.scope-hatch')).toHaveLength(0);
    expect(spectrumRendererHarness.lastOptions.spanHz).toBe(100_000);
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
    flushSync(); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ centerHz: 14_050_000, spanHz: 50_000 });
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-out"]')!.click();
    flushSync(); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ centerHz: 14_050_000, spanHz: 100_000 });
    expect(read().view).toEqual({ follow: 'vfo', spanHz: 100_000 });
    expect(target.querySelectorAll('.scope-hatch')).toHaveLength(0);
  });

  it('mounts without errors', () => {
    const target = mountPanel();
    expect(target.querySelector('.spectrum-panel')).not.toBeNull();
    expect(appTxHostHarness.controller).toBe(txHarness.controller);
    expect(txHarness.trace()).toEqual([]);
  });

  it('renders the toolbar section', () => {
    const target = mountPanel();
    // SpectrumToolbar renders inside the panel
    const panel = target.querySelector('.spectrum-panel');
    expect(panel).not.toBeNull();
    expect(panel!.children.length).toBeGreaterThan(0);
  });

  it('renders spectrum-with-scales area containing db-scale and spectrum-area', () => {
    const target = mountPanel();
    expect(target.querySelector('.spectrum-with-scales')).not.toBeNull();
    expect(target.querySelector('.db-scale')).not.toBeNull();
    expect(target.querySelector('.spectrum-area')).not.toBeNull();
  });

  it('renders waterfall area with waterfall-content', () => {
    const target = mountPanel();
    expect(target.querySelector('.waterfall-area')).not.toBeNull();
    expect(target.querySelector('.waterfall-content')).not.toBeNull();
  });

  it('hides numeric dB labels with AUTO on and restores the fixed ticks with AUTO off', () => {
    const target = mountPanel();
    // The tick elements stay in the layout and are only hidden.
    expect(target.querySelectorAll('.db-scale .tick:not(.hidden)')).toHaveLength(0);
    target.querySelector<HTMLButtonElement>('[data-testid="scope-auto-floor-toggle"]')!.click();
    flushSync();
    const ticks = target.querySelectorAll('.db-scale .tick:not(.hidden)');
    expect(ticks.length).toBe(4);
    const labels = Array.from(ticks).map((t) => t.textContent?.trim());
    expect(labels).toEqual(['0', '-20', '-40', '-60']);
  });

  it('acquires one runtime hardware-scope lease and lifetime-neutral subscriptions on mount', () => {
    mountPanel();
    expect(mockRuntime.acquireHardwareScope).toHaveBeenCalledTimes(1);
    expect(mockRuntime.acquireHardwareScope).toHaveBeenCalledWith('SpectrumPanel');
    expect(harnessChannels.scope?.connect).toHaveBeenCalledTimes(1);
    expect(mockRuntime.subscribeDx).toHaveBeenCalledTimes(1);
    expect(streamSubscriptions.hardware).toHaveBeenCalledTimes(1);
    expect(streamSubscriptions.audio_fft).not.toHaveBeenCalled();
  });

  it('releases the exact lease on OFF and acquires a fresh lease on ON', () => {
    const target = mountPanel();
    const toggle = target.querySelector<HTMLButtonElement>('.scope-demand-toggle')!;
    const firstLease = mockRuntime.acquireHardwareScope.mock.results[0].value;

    expect(toggle).not.toBeNull();
    expect(toggle.getAttribute('aria-pressed')).toBe('true');
    expect(toggle.textContent).toContain('VIEW ON');

    toggle.click();
    flushSync();
    expect(toggle.getAttribute('aria-pressed')).toBe('false');
    expect(toggle.textContent).toContain('VIEW OFF');
    expect(mockRuntime.releaseHardwareScope).toHaveBeenCalledTimes(1);
    expect(mockRuntime.releaseHardwareScope).toHaveBeenLastCalledWith(firstLease);

    toggle.click();
    flushSync();
    expect(toggle.getAttribute('aria-pressed')).toBe('true');
    expect(mockRuntime.acquireHardwareScope).toHaveBeenCalledTimes(2);
    const currentLease = mockRuntime.acquireHardwareScope.mock.results[1].value;
    expect(currentLease).not.toBe(firstLease);

    const component = components.pop()!;
    unmount(component);
    expect(mockRuntime.releaseHardwareScope).toHaveBeenCalledTimes(2);
    expect(mockRuntime.releaseHardwareScope).toHaveBeenLastCalledWith(currentLease);
    expect(runtimeHarness.state.dxUnsubscribe).toHaveBeenCalledTimes(1);
    expect(streamUnsubscriptions.hardware).toHaveBeenCalledTimes(1);
  });

  it('keeps OFF intent inert across runtime health, teardown, and remount', () => {
    const target = mountPanel();
    const toggle = target.querySelector<HTMLButtonElement>('.scope-demand-toggle')!;
    const releasedLease = mockRuntime.acquireHardwareScope.mock.results[0].value;

    toggle.click();
    runtimeHarness.state.mockScopeConnected = false;
    runtimeHarness.state.mockScopeConnected = true;
    flushSync();

    expect(toggle.getAttribute('aria-pressed')).toBe('false');
    expect(mockRuntime.acquireHardwareScope).toHaveBeenCalledTimes(1);
    expect(mockRuntime.releaseHardwareScope).toHaveBeenCalledTimes(1);

    unmount(components.pop()!);
    expect(mockRuntime.releaseHardwareScope).toHaveBeenCalledTimes(1);
    expect(mockRuntime.releaseHardwareScope).toHaveBeenLastCalledWith(releasedLease);

    mountPanel();
    const remountLease = mockRuntime.acquireHardwareScope.mock.results[1].value;
    expect(remountLease).not.toBe(releasedLease);
    unmount(components.pop()!);
    expect(mockRuntime.releaseHardwareScope).toHaveBeenNthCalledWith(2, remountLease);
  });

  it('renders demand ON without claiming an inactive channel is live', () => {
    runtimeHarness.state.mockScopeConnected = false;
    const target = mountPanel();

    expect(
      target.querySelector<HTMLButtonElement>('.scope-demand-toggle')?.getAttribute('aria-pressed'),
    ).toBe('true');
    expect(target.querySelector('.scope-disconnected-overlay')).not.toBeNull();
    expect(target.querySelector('.scope-demand-off-overlay')).toBeNull();
  });

  it('ignores shared runtime frames while VIEW is OFF', () => {
    const target = mountPanel();
    emitFrame();
    target.querySelector<HTMLButtonElement>('.scope-demand-toggle')!.click();
    emitFrame({ mode: 1, endFreq: 14_350_000 });
    expect(target.querySelector('.freq-axis')).toBeNull();
  });

  it('does not render freq-axis when no span data', () => {
    const target = mountPanel();
    // Without scope frames, spanHz = 0, so freq-axis is not rendered
    expect(target.querySelector('.freq-axis')).toBeNull();
  });

  it('shows the static CENTER reference from frequency evidence before any frame data', () => {
    // True CENTER: in SCROLL-C the marker moves across the fixed window, so
    // the stationary 50% reference needs scope mode 0, not the mode-2 default.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) });
    const target = mountPanel();
    // No frame has arrived (span 0), but the radio's observed frequency is
    // evidence enough for the stationary CENTER reference in BOTH areas
    // (MOR-2464); the passband shade stays absent — its geometry is not
    // available without the tuple.
    expect(target.querySelectorAll('.spectrum-area .tune-line, .waterfall-content .tune-line')).toHaveLength(2);
    expect(target.querySelector('.passband-overlay')).toBeNull();
  });

  it('unmounts cleanly without errors', () => {
    const target = mountPanel();
    const component = components.pop()!;
    expect(() => unmount(component)).not.toThrow();
    // Verify disconnect was called via the cleanup returned from onMount
    target.remove();
  });

  it('MOR-4463: a wheel over the 3D adjustments never tunes the radio; over the 3D trace it still does', async () => {
    const { setStackedTraceEnabled } = await import('$lib/stores/stacked-trace.svelte');
    setStackedTraceEnabled(true);
    vi.stubGlobal('Path2D', RecordedPath);
    try {
      authorityHarness.state.current = authority({ frequencyHz: 14_074_250 });
      const target = mountPanel();
      emitFrame({ sequence: 1 });
      flushSync();
      const pane = target.querySelector('[data-testid="stacked-trace"]')!;
      expect(pane).not.toBeNull();
      target.querySelector<HTMLButtonElement>('[data-testid="stacked-trace-tune"]')!.click();
      flushSync();
      const sliders = [...target.querySelectorAll<HTMLInputElement>('.tune-panel input[type="range"]')];
      expect(sliders).toHaveLength(10);
      for (const element of [...sliders, target.querySelector('.tune-panel')!,
        target.querySelector('[data-testid="stacked-trace-tune-reset"]')!]) expect(wheelAt(element, 0)).toBe(false);
      expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();

      expect(wheelAt(pane.querySelector('canvas')!, 250)).toBe(true);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_075_000, 0, 'step');
    } finally {
      setStackedTraceEnabled(false);
      vi.unstubAllGlobals();
    }
  });

  it('wheel snaps an off-grid Observation and emits one typed VFO intent', () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_074_250 });
    const target = mountPanel();
    expect(wheelAt(target.querySelector('.spectrum-area')!, 0)).toBe(true);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
    // MOR-1425 review B1: scroll-to-tune is a fixed one-step relative
    // gesture — it opts into the accumulate path explicitly.
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_075_000, 0, 'step');
    expect(mockRuntime.send).not.toHaveBeenCalled();
  });

  it('renders runtime hardware frames and DX spots', () => {
    const target = mountPanel();
    emitFrame({ mode: 1, endFreq: 14_350_000 });
    expect(target.querySelector('.freq-axis')).not.toBeNull();

    runtimeHarness.state.capturedDxMessage?.({
      type: 'dx_spot',
      spot: {
        spotter: 'N0CALL',
        freq: 14_175_000,
        call: 'K1ABC',
        comment: 'test',
        time_utc: '1200',
        timestamp: 1,
      },
    });
    flushSync();
    expect(target.querySelector('.dx-badge')?.textContent).toContain('K1ABC');
  });

  it('keeps all scope transport and health authority behind the runtime facade', () => {
    for (const legacyAuthority of [
      'getChannel',
      'onMessage',
      'sendCommand',
      'setScopeConnected',
      'markScopeFrame',
    ]) {
      expect(spectrumPanelSource).not.toContain(legacyAuthority);
    }
    expect(spectrumPanelSource).toContain('runtime.acquireHardwareScope');
    expect(spectrumPanelSource).toContain("runtime.scope.stream(sourceIsAudio ? 'audio_fft' : 'hardware')");
    expect(spectrumPanelSource).toContain('runtime.subscribeDx');
    expect(spectrumPanelSource).not.toContain('runtime.send');
    expect(spectrumPanelSource).not.toContain('patchActiveReceiver');
    expect(spectrumPanelSource).not.toContain('patchReceiver');
    expect(spectrumPanelSource).not.toContain("stores/radio.svelte");
    expect(spectrumPanelSource).not.toContain('getCapabilities');
    expect(spectrumPanelSource).not.toContain('resolveFilterModeConfig');
    expect(spectrumPanelSource).not.toContain('tuneBy');
    expect(spectrumPanelSource).not.toContain('getDragInterval');
  });
});

describe('SpectrumPanel no-source overlay precedence (MOR-4798)', () => {
  beforeEach(() => {
    runtimeHarness.state.currentCaps = Object.freeze({ scope: false });
  });

  it('clears the no-source note when live frames arrive without a capability update', () => {
    const target = mountPanel();
    expect(target.querySelector('[data-testid="scope-no-source-overlay"]')).not.toBeNull();

    emitFrame();

    expect(target.querySelector('[data-testid="scope-no-source-overlay"]')).toBeNull();
    expect(target.querySelector('.scope-disconnected-overlay')).toBeNull();
  });

  it.each(['transmitting', 'hidden'] as const)('prioritizes %s over no source until live frames return', (state) => {
    if (state === 'transmitting') txHarness.emitServerSnapshot({ observedPtt: 'on' });
    else runtimeHarness.state.currentRadioHealth = {
      serverReachable: true, radioLink: 'connected', readiness: 'ready', likelyCause: 'unknown',
      sinceMs: 0, lastError: null, scopeHidden: true,
    };
    const target = mountPanel();
    const selector = state === 'transmitting' ? '[data-testid="scope-tx-overlay"]' : '[data-testid="scope-hidden-overlay"]';
    expect(target.querySelector(selector)).not.toBeNull();
    expect(target.querySelector('[data-testid="scope-no-source-overlay"]')).toBeNull();

    emitFrame();

    expect(target.querySelector(selector)).toBeNull();
    expect(target.querySelector('[data-testid="scope-no-source-overlay"]')).toBeNull();
    expect(target.querySelector('.scope-disconnected-overlay')).toBeNull();
  });
});

describe('SpectrumPanel TX-known overlay (MOR-2859)', () => {
  it('shows the transmitting message instead of the disconnected overlay when TX is known', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'on' });
    runtimeHarness.state.mockScopeConnected = false;
    const target = mountPanel();

    expect(target.querySelector('[data-testid="scope-tx-overlay"]')?.textContent)
      .toBe('Transmitting — the radio sends no panorama during transmit');
    expect(target.querySelector('.scope-disconnected-overlay')).toBeNull();
  });

  it('keeps the disconnected overlay on RX with no frame', () => {
    runtimeHarness.state.mockScopeConnected = false;
    const target = mountPanel();

    expect(target.querySelector('.scope-disconnected-overlay')).not.toBeNull();
    expect(target.querySelector('[data-testid="scope-tx-overlay"]')).toBeNull();
  });

  it('keeps the disconnected overlay when TX is only uncertain', () => {
    txHarness.emitServerSnapshot({ intent: 'ptt', observedPtt: 'off' });
    runtimeHarness.state.mockScopeConnected = false;
    const target = mountPanel();

    expect(target.querySelector('.scope-disconnected-overlay')).not.toBeNull();
    expect(target.querySelector('[data-testid="scope-tx-overlay"]')).toBeNull();
  });

  it('shows no overlay when TX is known and frames are live', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'on' });
    const target = mountPanel();
    emitFrame();

    expect(target.querySelector('[data-testid="scope-tx-overlay"]')).toBeNull();
    expect(target.querySelector('.scope-disconnected-overlay')).toBeNull();
  });
});

describe('SpectrumPanel scope-hidden-on-the-radio note (MOR-4014)', () => {
  // The wire -> store -> runtime -> panel chain, on the documents the real
  // server delivers, is SpectrumPanel.scope-hidden-wire.component.test.ts
  // (paired with tests/test_scope_hidden_wire_seam_mor4014.py). These cases
  // pin the panel's own rules over the runtime fact.
  const health = (scopeHidden?: boolean | null): RadioHealthPublic => ({
    serverReachable: true, radioLink: 'connected', readiness: 'ready', likelyCause: 'unknown',
    sinceMs: 0, lastError: null, ...(scopeHidden === undefined ? {} : { scopeHidden }),
  });

  it('keeps the ordinary disconnect overlay when the radio does not report the scope hidden', () => {
    for (const value of [null, health(), health(null), health(false)]) {
      runtimeHarness.state.currentRadioHealth = value;
      runtimeHarness.state.mockScopeConnected = false;
      const target = mountPanel();

      expect(target.querySelector('[data-testid="scope-hidden-overlay"]')).toBeNull();
      expect(target.querySelector('.scope-disconnected-overlay')).not.toBeNull();
    }
  });

  it('does not show the radio-menu note for an IQ-FFT or audio-FFT source', () => {
    for (const [scopeSource, sourceId] of [['sdr', 'iq_fft'], ['audio_fft', 'audio_fft']] as const) {
      runtimeHarness.state.currentCaps = validateCapabilities({
        ...IC7300_CAPABILITIES, scopeSource, scopeSources: [sourceId], scopeDefaultSourceId: sourceId,
      });
      runtimeHarness.state.currentRadioHealth = health(true);
      runtimeHarness.state.mockScopeConnected = false;
      const target = mountPanel();

      expect(target.querySelector('[data-testid="scope-hidden-overlay"]')).toBeNull();
    }
  });

  it('keeps the transmitting overlay while TX is known', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'on' });
    runtimeHarness.state.currentRadioHealth = health(true);
    runtimeHarness.state.mockScopeConnected = false;
    const target = mountPanel();

    expect(target.querySelector('[data-testid="scope-tx-overlay"]')).not.toBeNull();
    expect(target.querySelector('[data-testid="scope-hidden-overlay"]')).toBeNull();
  });

  it('clears the note as soon as live frames return, before the next health update', () => {
    runtimeHarness.state.currentRadioHealth = health(true);
    runtimeHarness.state.mockScopeConnected = false;
    const target = mountPanel();
    expect(target.querySelector('[data-testid="scope-hidden-overlay"]')).not.toBeNull();

    runtimeHarness.state.mockScopeConnected = true; // health still says hidden
    emitFrame();
    flushSync();

    expect(target.querySelector('[data-testid="scope-hidden-overlay"]')).toBeNull();
  });
});

describe('SpectrumPanel spectrum/waterfall separator (MOR-2461)', () => {
  function splitElements(target: HTMLElement) {
    const region = target.querySelector<HTMLElement>('.spectrum-split-region')!;
    const axis = target.querySelector<HTMLElement>('.freq-axis');
    const separator = target.querySelector<HTMLElement>('[role="separator"]')!;
    verticalRect(region, 0, 400);
    if (axis) verticalRect(axis, 120, 20);
    verticalRect(separator, 140, 8);
    return { region, axis, separator };
  }

  it('renders a focusable horizontal separator and falls back safely for invalid storage', () => {
    storageMap.set('rigplane-spectrum-split-ratio', 'not-a-ratio');
    const target = mountPanel();
    const { region, separator } = splitElements(target);

    expect(separator.getAttribute('aria-orientation')).toBe('horizontal');
    expect(separator.tabIndex).toBe(0);
    expect(separator.getAttribute('aria-valuenow')).toBe('30');
    expect(separator.getAttribute('aria-valuemin')).toBe('20');
    expect(separator.getAttribute('aria-valuemax')).toBe('80');
    expect(region.style.gridTemplateRows).toContain('0.3fr');
    expect(region.style.gridTemplateRows).toContain('0.7fr');
    expect(region.style.gridTemplateRows).toContain('20px 8px');
  });

  it('MOR-4463: starts from the share its host asks for, until the user has dragged the divider', () => {
    const { region, separator } = splitElements(mountPanel({ defaultSplitRatio: 0.38 }));
    expect(separator.getAttribute('aria-valuenow')).toBe('38');
    expect(region.style.gridTemplateRows).toContain('0.38fr');

    storageMap.set('rigplane-spectrum-split-ratio', '0.62');
    const dragged = splitElements(mountPanel({ defaultSplitRatio: 0.38 }));
    expect(dragged.separator.getAttribute('aria-valuenow')).toBe('62');
  });

  it('restores a normalized persisted ratio without remounting either canvas', () => {
    storageMap.set('rigplane-spectrum-split-ratio', '0.62');
    const target = mountPanel();
    const { region, separator } = splitElements(target);
    const spectrumCanvas = target.querySelector('.spectrum-area canvas');
    const waterfallCanvas = target.querySelector('.waterfall-content canvas');

    expect(separator.getAttribute('aria-valuenow')).toBe('62');
    expect(region.style.gridTemplateRows).toContain('0.62fr');
    window.dispatchEvent(new Event('resize'));
    target.querySelector<HTMLButtonElement>('[title="Expand spectrum"]')!.click();
    flushSync();

    expect(target.querySelector('.spectrum-panel')?.classList.contains('fullscreen')).toBe(true);
    expect(separator.getAttribute('aria-valuenow')).toBe('62');
    expect(region.style.gridTemplateRows).toContain('0.62fr');
    expect(target.querySelector('.spectrum-area canvas')).toBe(spectrumCanvas);
    expect(target.querySelector('.waterfall-content canvas')).toBe(waterfallCanvas);
  });

  it('captures pointer drag, clamps to practical minimum heights, and persists the ratio', () => {
    const target = mountPanel();
    const { separator } = splitElements(target);
    const spectrumCanvas = target.querySelector('.spectrum-area canvas');
    const waterfallCanvas = target.querySelector('.waterfall-content canvas');

    pointer(separator, 'pointerdown', 71, 10, { clientY: 250 });
    expect(HTMLElement.prototype.setPointerCapture).toHaveBeenCalledWith(71);
    expect(Number(separator.getAttribute('aria-valuenow'))).toBe(61);
    expect(Number(storageMap.get('rigplane-spectrum-split-ratio'))).toBeCloseTo(226 / 372);

    pointer(separator, 'pointermove', 71, 10, { clientY: -100 });
    expect(separator.getAttribute('aria-valuenow')).toBe('20');
    pointer(separator, 'pointermove', 71, 10, { clientY: 1000 });
    expect(Number(separator.getAttribute('aria-valuenow'))).toBe(78);

    pointer(separator, 'pointerup', 71, 10, { clientY: 300 });
    expect(HTMLElement.prototype.releasePointerCapture).toHaveBeenCalledWith(71);
    const completed = separator.getAttribute('aria-valuenow');
    pointer(separator, 'pointermove', 71, 10, { clientY: 100 });
    expect(separator.getAttribute('aria-valuenow')).toBe(completed);
    expect(target.querySelector('.spectrum-area canvas')).toBe(spectrumCanvas);
    expect(target.querySelector('.waterfall-content canvas')).toBe(waterfallCanvas);
  });

  it('cleans up matching cancel and lost capture without emitting a radio command', () => {
    const target = mountPanel();
    const { separator } = splitElements(target);

    pointer(separator, 'pointerdown', 72, 10, { clientY: 200 });
    pointer(separator, 'pointercancel', 72, 10, { clientY: 200 });
    const afterCancel = separator.getAttribute('aria-valuenow');
    pointer(separator, 'pointermove', 72, 10, { clientY: 300 });
    expect(separator.getAttribute('aria-valuenow')).toBe(afterCancel);

    pointer(separator, 'pointerdown', 73, 10, { clientY: 220 });
    pointer(separator, 'lostpointercapture', 73, 10, { clientY: 220 });
    const afterLost = separator.getAttribute('aria-valuenow');
    pointer(separator, 'pointermove', 73, 10, { clientY: 300 });
    expect(separator.getAttribute('aria-valuenow')).toBe(afterLost);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
    expect(mockRuntime.send).not.toHaveBeenCalled();
  });

  it('supports ArrowUp, ArrowDown, Home, and End while isolating wheel intent', () => {
    storageMap.set('rigplane-spectrum-split-ratio', '0.5');
    const target = mountPanel();
    const { separator } = splitElements(target);
    const key = (value: string) => {
      separator.dispatchEvent(new KeyboardEvent('keydown', { key: value, bubbles: true }));
      flushSync();
    };

    key('ArrowUp');
    expect(separator.getAttribute('aria-valuenow')).toBe('45');
    key('ArrowDown');
    expect(separator.getAttribute('aria-valuenow')).toBe('50');
    key('Home');
    expect(separator.getAttribute('aria-valuenow')).toBe('20');
    key('End');
    expect(separator.getAttribute('aria-valuenow')).toBe('78');

    separator.dispatchEvent(new WheelEvent('wheel', {
      deltaY: -100, bubbles: true, cancelable: true,
    }));
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
    expect(mockRuntime.send).not.toHaveBeenCalled();
    expect(Number(storageMap.get('rigplane-spectrum-split-ratio')))
      .toBeCloseTo(1 - 80 / 372);
  });

  // MOR-2512 — Ctrl/Alt/Meta+Arrow belongs to the global keyboard map
  // (Ctrl+ArrowUp/Down adjust_af_level); the separator must neither step
  // nor swallow the event so the window-level global handler sees it.
  it('leaves Ctrl+ArrowUp to the global keyboard map', () => {
    storageMap.set('rigplane-spectrum-split-ratio', '0.5');
    const target = mountPanel();
    const { separator } = splitElements(target);
    separator.focus();
    const event = new KeyboardEvent('keydown', {
      key: 'ArrowUp', ctrlKey: true, bubbles: true, cancelable: true,
    });
    separator.dispatchEvent(event);
    flushSync();

    expect(separator.getAttribute('aria-valuenow')).toBe('50');
    expect(event.defaultPrevented).toBe(false);
  });
});

describe('SpectrumPanel Observation authority and final-gesture intents', () => {
  it('binds the existing handler singletons once and uses the merged selector with state and caps', () => {
    mountPanel();
    // EiBiBrowser binds the same shared singleton independently; the Panel's
    // own source call is asserted exactly below.
    expect(handlerHarness.getVfoHandlers).toHaveBeenCalledTimes(2);
    expect(handlerHarness.getFilterHandlers).toHaveBeenCalledOnce();
    expect(authorityHarness.toSpectrumAuthority).toHaveBeenCalledWith(
      mockRuntime.state,
      mockRuntime.caps,
    );
    expect(spectrumPanelSource.match(/getVfoHandlers\(\)/g)).toHaveLength(1);
    expect(spectrumPanelSource.match(/getFilterHandlers\(\)/g)).toHaveLength(1);
    expect(spectrumPanelSource).toContain('toSpectrumAuthority(runtime.state, runtime.caps)');
    expect(spectrumPanelSource).toContain('let scopeMode = $derived(scopeControlsMode ?? frameScopeMode)');
    expect(spectrumPanelSource).not.toContain('function toSpectrumAuthority');
    expect(spectrumPanelSource).not.toContain('function snapSpectrumFilterWidth');
  });

  it('routes an actual WaterfallCanvas tap exactly once without a parent duplicate', () => {
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const canvas = waterfall.querySelector('canvas')!;
    pointer(canvas, 'pointerdown', 4, 100);
    pointer(canvas, 'pointerup', 4, 100);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_050_000, 0);
    expect(mockRuntime.send).not.toHaveBeenCalled();
  });

  it('routes a DX tune exactly once through the typed VFO singleton', () => {
    const target = mountPanel();
    emitFrame();
    runtimeHarness.state.capturedDxMessage?.({
      type: 'dx_spot',
      spot: {
        spotter: 'N0CALL', freq: 14_075_410, call: 'K1ABC', comment: 'test',
        time_utc: '1200', timestamp: 1,
      },
    });
    flushSync();
    target.querySelector<HTMLButtonElement>('.dx-badge')!.click();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_075_000, 0);
  });

  it('rejects tap and wheel when current Observation frequency is missing', () => {
    authorityHarness.state.current = authority({ frequencyHz: null });
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const canvas = waterfall.querySelector('canvas')!;
    pointer(canvas, 'pointerdown', 5, 150);
    pointer(canvas, 'pointerup', 5, 150);
    expect(wheelAt(waterfall, 0)).toBe(true);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    authorityHarness.state.current = authority();
    refreshSpectrumAuthority();
    flushSync();
    expect(wheelAt(waterfall, 250)).toBe(true);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_051_000, 0, 'step');
  });

  it('submits a paced drag target and final snapped VFO intent on stable pointer-up', () => {
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 7, 100);
    pointer(spectrum, 'pointermove', 7, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_040_000, 0, 'drag');
    pointer(spectrum, 'pointerup', 7, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_040_000, 0);
  });

  it('MOR-6039: holds the tuning gesture from press to release, cancel and lost capture', () => {
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    const release = vi.fn();
    handlerHarness.holdTuningGesture.mockReturnValue(release);
    for (const [index, end] of (['pointerup', 'pointercancel', 'lostpointercapture'] as const).entries()) {
      const pointerId = 20 + index;
      pointer(spectrum, 'pointerdown', pointerId, 100);
      expect(handlerHarness.holdTuningGesture).toHaveBeenLastCalledWith(0);
      pointer(spectrum, 'pointermove', pointerId, 120);
      expect(release).toHaveBeenCalledTimes(index);
      pointer(spectrum, end, pointerId, 120);
      expect(release).toHaveBeenCalledTimes(index + 1);
    }
    expect(handlerHarness.holdTuningGesture).toHaveBeenCalledTimes(3);
  });

  it('tunes a below-threshold spectrum release to the clicked frequency and emits zero for a no-change drag', () => {
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 8, 100);
    pointer(spectrum, 'pointermove', 8, 104);
    pointer(spectrum, 'pointerup', 8, 104);
    // MOR-2464 click-to-tune: below the drag threshold the release is a
    // click — it tunes to the clicked position (104/200 of the 100 kHz
    // span → 14_052_000 snapped), not a pan.
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_052_000, 0);

    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    rect(spectrum, 0, 100_000);
    pointer(spectrum, 'pointerdown', 9, 100);
    pointer(spectrum, 'pointermove', 9, 106);
    pointer(spectrum, 'pointerup', 9, 106);
    // An above-threshold drag whose snapped target equals the observed
    // frequency stays silent — and must not fall through to a click tune.
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
  });

  it('matching drag cancel preserves the accepted move and never finalizes', () => {
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 10, 100);
    pointer(spectrum, 'pointermove', 10, 120);
    pointer(spectrum, 'pointercancel', 10, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_040_000, 0, 'drag');
  });

  it('wrong-pointer up emits zero and preserves the real drag completion', () => {
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 11, 100);
    pointer(spectrum, 'pointermove', 11, 120);
    pointer(spectrum, 'pointerup', 12, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_040_000, 0, 'drag');
    pointer(spectrum, 'pointerup', 11, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
  });

  it('keeps resize moves local and commits one snapped width with captured identity', () => {
    const captured = authority();
    authorityHarness.state.current = captured;
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector<HTMLButtonElement>('.passband-resize-zone')!;
    expect(zone).not.toBeNull();
    pointer(zone, 'pointerdown', 21, 100);
    pointer(waterfall, 'pointermove', 21, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
    pointer(waterfall, 'pointerup', 21, 130);
    expect(authorityHarness.snapSpectrumFilterWidth).toHaveBeenCalledWith(2_700, captured.rule);
    expect(handlerHarness.filter.onFilterWidthCommit).toHaveBeenCalledOnce();
    expect(handlerHarness.filter.onFilterWidthCommit).toHaveBeenCalledWith(2_700, 0, 17);
  });

  it('projects each resize move immediately and keeps only the busy lifecycle target after release (MOR-1649)', () => {
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector<HTMLButtonElement>('.passband-resize-zone')!;
    const overlay = () => waterfall.querySelector<HTMLElement>('.passband-overlay')!;

    expect(overlay().style.width).toBe('24%');
    pointer(zone, 'pointerdown', 42, 100);
    passbandHarness.rawWidth = 2_500;
    pointer(waterfall, 'pointermove', 42, 120);
    expect(overlay().style.width).toBe('25%');
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();

    passbandHarness.rawWidth = 2_700;
    pointer(waterfall, 'pointermove', 42, 130);
    expect(overlay().style.width).toBe('27%');
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();

    setFilterWidthLifecycle(pendingFilterWidthLifecycle(2_700));
    flushSync();
    pointer(waterfall, 'pointerup', 42, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).toHaveBeenCalledOnce();
    expect(overlay().style.width).toBe('27%');

    authorityHarness.state.current = authority({ filterWidthHz: 2_700 });
    refreshSpectrumAuthority();
    setFilterWidthLifecycle({ confirmed: 2_700, phase: 'confirmed', presentation: {
      lifecycleId: 'width-2700', transitionId: 'width-2700-confirmed', receiver: 0,
      sessionEpoch: 17, target: 2_700, status: 'confirmed',
    } });
    flushSync();
    expect(overlay().style.width).toBe('27%');

    authorityHarness.state.current = authority();
    refreshSpectrumAuthority();
    for (const outcome of ['failed', 'timed-out', 'cancelled'] as const) {
      setFilterWidthLifecycle({
        target: null,
        phase: 'idle',
        busy: false,
        outcome: { phase: outcome },
        presentation: {
          lifecycleId: `width-2700-${outcome}`,
          transitionId: `width-2700-${outcome}`,
          receiver: 0,
          sessionEpoch: 17,
          target: 2_700,
          status: outcome,
        },
      });
      flushSync();
      expect(overlay().style.width).toBe('24%');
    }
  });

  it('does not project a busy width lifecycle for another receiver', () => {
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    setFilterWidthLifecycle(pendingFilterWidthLifecycle(2_700, 1));
    flushSync();

    expect(waterfall.querySelector<HTMLElement>('.passband-overlay')?.style.width).toBe('24%');
  });

  it('abandons an active resize projection after receiver authority drifts', () => {
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector<HTMLButtonElement>('.passband-resize-zone')!;
    const overlay = () => waterfall.querySelector<HTMLElement>('.passband-overlay')!;

    pointer(zone, 'pointerdown', 43, 100);
    passbandHarness.rawWidth = 2_700;
    pointer(waterfall, 'pointermove', 43, 130);
    expect(overlay().style.width).toBe('27%');

    authorityHarness.state.current = authority({ receiver: 1 });
    refreshSpectrumAuthority();
    flushSync();
    expect(overlay()).toBeNull();

    pointer(waterfall, 'pointerup', 43, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
  });

  it('renders and resizes a fresh PBT-only IC-7300 passband via the production selector (MOR-1649)', () => {
    runtimeHarness.state.currentState = freshPbtOnlyIc7300State();
    runtimeHarness.state.currentCaps = IC7300_STEPPED_CAPABILITIES;
    authorityHarness.state.useProductionSelector = true;
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector<HTMLButtonElement>('.passband-resize-zone');

    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    expect(zone).not.toBeNull();
    pointer(zone!, 'pointerdown', 41, 100);
    pointer(waterfall, 'pointermove', 41, 130);
    pointer(waterfall, 'pointerup', 41, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).toHaveBeenCalledWith(2_800, 0, 1);
  });

  it('normalizes fixed-frame resize X around the captured carrier rather than sample center', () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_025_000, scopeControls: testScopeControls(1) });
    const target = mountPanel();
    emitFrame({ mode: 1 });
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector<HTMLButtonElement>('.passband-resize-zone')!;
    pointer(zone, 'pointerdown', 22, 100);
    pointer(waterfall, 'pointermove', 22, 100);
    pointer(waterfall, 'pointerup', 22, 100);
    expect(passbandHarness.getFilterWidthFromRightEdgeHz).toHaveBeenCalledWith(
      'USB', 0, 25_000,
    );
  });

  it('matching resize cancel emits zero and a wrong pointer preserves the real completion', () => {
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector<HTMLButtonElement>('.passband-resize-zone')!;
    pointer(zone, 'pointerdown', 23, 100);
    pointer(waterfall, 'pointermove', 23, 130);
    pointer(waterfall, 'pointercancel', 23, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();

    pointer(zone, 'pointerdown', 24, 100);
    pointer(waterfall, 'pointermove', 24, 130);
    pointer(waterfall, 'pointerup', 25, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
    pointer(waterfall, 'pointerup', 24, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).toHaveBeenCalledOnce();
  });

  it.each([
    ['filter shape', { filterShape: 2 }],
    ['scope controls', { scopeControls: testScopeControls(3) }],
  ])('keeps resize completion through unrelated %s churn', (_label, overrides) => {
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector<HTMLButtonElement>('.passband-resize-zone')!;
    pointer(zone, 'pointerdown', 26, 100);
    pointer(waterfall, 'pointermove', 26, 130);
    authorityHarness.state.current = authority(overrides);
    pointer(waterfall, 'pointerup', 26, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).toHaveBeenCalledOnce();
  });

  it('rejects resize completion after passband identity or frame-geometry drift', () => {
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector<HTMLButtonElement>('.passband-resize-zone')!;
    pointer(zone, 'pointerdown', 27, 100);
    pointer(waterfall, 'pointermove', 27, 130);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_100 });
    pointer(waterfall, 'pointerup', 27, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();

    authorityHarness.state.current = authority();
    pointer(zone, 'pointerdown', 27, 100);
    pointer(waterfall, 'pointermove', 27, 130);
    emitFrame({ endFreq: 14_101_000 });
    pointer(waterfall, 'pointerup', 27, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
  });

  it('rejects a resize candidate equal to the captured observed width', () => {
    passbandHarness.rawWidth = 2_400;
    const target = mountPanel();
    emitFrame();
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector<HTMLButtonElement>('.passband-resize-zone')!;
    pointer(zone, 'pointerdown', 28, 100);
    pointer(waterfall, 'pointermove', 28, 130);
    pointer(waterfall, 'pointerup', 28, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
  });

  it.each([
    ['provider generation', { providerGeneration: 18 }],
    ['physical receiver', { receiver: 1 as const }],
    ['frequency', { frequencyHz: 14_050_300 }],
  ])('rejects final drag after %s drift', (_label, overrides) => {
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 30, 100);
    pointer(spectrum, 'pointermove', 30, 120);
    authorityHarness.state.current = authority(overrides);
    pointer(spectrum, 'pointerup', 30, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_040_000, 0, 'drag');
  });

  // MOR-1497: plain drag-to-pan only moves frequency, so drift in passband
  // fields it never reads must NOT abort an otherwise-stable pan. Before the
  // fix these all shared one full-digest recheck with passband-resize, which
  // made irrelevant field churn spuriously cancel a completed drag.
  it.each([
    ['mode', { mode: 'LSB' }],
    ['filter', { filter: 'FIL2' }],
    ['width', { filterWidthHz: 2_500 }],
    ['IF shift', { ifShiftHz: 50 }],
    ['PBT inner', { pbtInnerHz: 50 }],
    ['PBT outer', { pbtOuterHz: 50 }],
    ['filter shape', { filterShape: 2 }],
    ['DATA', { dataMode: 1 }],
    ['rule', { rule: Object.freeze({ kind: 'step' as const, minHz: 200, maxHz: 5_000, stepHz: 100 }) }],
    ['scope controls', { scopeControls: testScopeControls(3) }],
  ])('completes final drag despite %s drift, which plain panning does not depend on (MOR-1497)', (_label, overrides) => {
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 33, 100);
    pointer(spectrum, 'pointermove', 33, 120);
    authorityHarness.state.current = authority(overrides);
    pointer(spectrum, 'pointerup', 33, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_040_000, 0);
  });

  // MOR-1497 regression: drag-to-pan was gated on completeGestureAuthority(false),
  // which required mode/filterWidthHz/ifShiftHz to all be non-null. On Icom
  // radios ifShiftHz is structurally unobservable (PBT-only, no IF-shift
  // command) so the gate returned null forever and every drag silently
  // no-op'd behind a grab cursor that promised it would work.
  it('completes a plain drag when filter width and IF shift are unobserved (MOR-1497)', () => {
    authorityHarness.state.current = authority({ filterWidthHz: null, ifShiftHz: null });
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 40, 100);
    pointer(spectrum, 'pointermove', 40, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_040_000, 0, 'drag');
    pointer(spectrum, 'pointerup', 40, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_040_000, 0);
  });

  // MOR-1497: the grab cursor is decorative CSS unless it reflects whether a
  // drag is actually possible — withhold it exactly when the drag-start gate
  // (frequency authority AND usable sample geometry) would refuse the gesture.
  it('withholds the draggable cursor class until both frequency authority and scope geometry exist (MOR-1497)', () => {
    authorityHarness.state.current = authority({ frequencyHz: null });
    const withoutFreq = mountPanel();
    expect(withoutFreq.querySelector('.spectrum-area')?.classList.contains('draggable')).toBe(false);
    expect(withoutFreq.querySelector('.waterfall-content')?.classList.contains('draggable')).toBe(false);

    authorityHarness.state.current = authority({ filterWidthHz: null, ifShiftHz: null });
    const withFreqOnly = mountPanel();
    // Before the first scope frame the sample geometry is unusable
    // (endFreq <= startFreq) and handleDragStart would bail — the cursor
    // must not promise a drag that cannot happen.
    expect(withFreqOnly.querySelector('.spectrum-area')?.classList.contains('draggable')).toBe(false);
    expect(withFreqOnly.querySelector('.waterfall-content')?.classList.contains('draggable')).toBe(false);

    emitFrame();
    expect(withFreqOnly.querySelector('.spectrum-area')?.classList.contains('draggable')).toBe(true);
    expect(withFreqOnly.querySelector('.waterfall-content')?.classList.contains('draggable')).toBe(true);
  });

  it.each([
    ['frame mode', { mode: 1 }],
    ['start edge', { startFreq: 13_999_000 }],
    ['end edge', { endFreq: 14_101_000 }],
  ])('rejects final drag after %s drift', (_label, frameOverride) => {
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 31, 100);
    pointer(spectrum, 'pointermove', 31, 120);
    emitFrame(frameOverride);
    pointer(spectrum, 'pointerup', 31, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_040_000, 0, 'drag');
  });

  it('rejects final drag after measured element-width drift', () => {
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 32, 100);
    pointer(spectrum, 'pointermove', 32, 120);
    rect(spectrum, 0, 240);
    pointer(spectrum, 'pointerup', 32, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_040_000, 0, 'drag');
  });

  it('hides confirmed carrier/passband for missing Observation while retaining sample plane pixels', async () => {
    authorityHarness.state.current = null;
    const target = mountPanel();
    emitFrame();
    expect(target.querySelector('.freq-axis')).not.toBeNull();
    // A mode-less v2 frame does not prove CENTER when control facts are missing.
    expect(target.querySelectorAll('.spectrum-area .tune-line, .waterfall-content .tune-line')).toHaveLength(0);
    expect(target.querySelector('.passband-overlay')).toBeNull();
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ spanHz: 100_000, sampleSpanHz: 100_000, showTuneIndicator: false, tuneHz: 0 });
    expect(spectrumRendererHarness.render.mock.calls.at(-1)?.[1]).toHaveLength(475);
  });

  it('hides confirmed carrier/passband when Observation is outside fixed sample edges', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_200_000, scopeControls: testScopeControls(1) });
    const target = mountPanel();
    emitFrame({ mode: 1 });
    expect(target.querySelector('.tune-line')).toBeNull();
    expect(target.querySelector('.passband-overlay')).toBeNull();
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.lastOptions).toMatchObject({ spanHz: 100_000, sampleSpanHz: 100_000, showTuneIndicator: false, tuneHz: 0 });
  });

  // MOR-4214: the radio-owned window follows the OBSERVED scope-control
  // readback; the frame's context mode is only the fallback while the
  // readback is unobserved (it reads 0 through a reconnect while the radio is
  // still in FIX). Pixel geometry stays the frame's own.
  it('keeps the observed scope-control mode authoritative over the frame mode, pixels from the frame', async () => {
    authorityHarness.state.current = authority({
      frequencyHz: 14_025_000,
      scopeControls: testScopeControls(3),
    });
    const target = mountPanel();
    emitFrame({ mode: 0 });
    // Readback S-F (3) is a radio-owned window: the marker is proportional
    // in the 14.000-14.100 frame window, not centred.
    expect(target.querySelector<HTMLElement>('.tune-line')?.style.left).toBe('25%');
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    // A radio-owned window is drawn proportionally: the renderer is told mode 1.
    expect(spectrumRendererHarness.lastOptions.scopeMode).toBe(1);
    expect(spectrumRendererHarness.render.mock.calls.at(-1)?.[1]).toHaveLength(475);
  });

  it('falls back to the frame mode while the scope-control readback is unobserved', async () => {
    const unobserved: ScopeControlsViewModel = {
      ...testScopeControls(0),
      mode: Object.freeze({
        reading: Object.freeze({ status: 'unknown' as const }),
        availability: Object.freeze({ structural: true, operational: true }),
      }) as ScopeControlsViewModel['mode'],
    };
    authorityHarness.state.current = authority({ frequencyHz: 14_025_000, scopeControls: unobserved });
    const target = mountPanel();
    emitFrame({ mode: 1 });
    expect(target.querySelector<HTMLElement>('.tune-line')?.style.left).toBe('25%');
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.lastOptions.scopeMode).toBe(1);
  });

  it.each([
    ['mode', { mode: null }],
    ['width', { filterWidthHz: null }],
    ['IF shift', { ifShiftHz: null }],
  ])('never defaults missing %s into a confirmed passband', (_label, overrides) => {
    authorityHarness.state.current = authority(overrides);
    const target = mountPanel();
    emitFrame();
    expect(target.querySelector('.passband-overlay')).toBeNull();
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
  });

  it('allows a confirmed overlay but no resize permission when the rule is missing', () => {
    authorityHarness.state.current = authority({ rule: null });
    const target = mountPanel();
    emitFrame();
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
  });

  it('rejects fixed resize capture when confirmed frequency is outside the sample plane', () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_200_000, scopeControls: testScopeControls(1) });
    const target = mountPanel();
    emitFrame({ mode: 1 });
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
  });

  it('shrinks the scope-metadata owners to the single ingress adapter (MOR-4270)', () => {
    const owners = authorityPluginSource.match(
      /const SCOPE_METADATA_OWNERS = new Set\(\[([\s\S]*?)\]\);/,
    )!;
    expect([...owners[1].matchAll(/'([^']+)'/g)].map((match) => match[1])).toEqual([
      'src/lib/runtime/adapters/scope-adapter.ts',
    ]);
    expect(owners[1]).not.toContain('SpectrumPanel.svelte');
    expect(owners[1]).not.toContain('AmberScope');
    expect(owners[1]).not.toContain('AmberCockpit');
    expect(owners[1]).not.toContain('AudioSpectrumPanel');
    expect(owners[1]).not.toContain('scope-stream.ts');
    expect(owners[1]).not.toContain('scope-frame.ts');
    expect(authorityContractSource).toContain('id = "spectrum_payload"');
    const guard = authorityContractSource.split('id = "scope_metadata_owner"')[1].split('[[guards]]')[0];
    expect([...guard.matchAll(/path = "([^"]+)", count = (\d+)/g)].map((match) => [match[1], Number(match[2])])).toEqual([
      ['src/lib/runtime/adapters/scope-adapter.ts', 1],
    ]);
    const payload = authorityContractSource.split('id = "spectrum_payload"')[1].split('[[families]]')[0];
    expect(payload.match(/surfaces = \[(.*?)\]/)?.[1]).toBe('"frontend/src/components/spectrum/SpectrumPanel.svelte"');
  });
});

// MOR-3677 — the passband-unknown chip: when the radio's width answer is
// honest-but-Hz-less (its own mode default, NARROW, or an observed "no Hz
// for this mode"), the spectrum says WHY with a text chip instead of
// silently drawing no passband geometry at all. The chip is NOT gated on
// `tuneVisible` and never draws an overlay, a shaded region, or a
// full-width fill — there is no geometry to draw.
describe('SpectrumPanel passband-unknown chip (MOR-3677)', () => {
  function mountWithDisplay(display: FilterWidthDisplay | null): HTMLElement {
    authorityHarness.state.current = authority({
      filterWidthDisplay: display,
      filterWidthHz: display !== null && display.state === 'known' ? display.hz : null,
    });
    const target = mountPanel();
    emitFrame();
    return target;
  }

  it.each([
    ['radio-default', { state: 'radio-default' } as FilterWidthDisplay, 'Radio default'],
    ['narrow', { state: 'narrow' } as FilterWidthDisplay, 'Narrow (radio)'],
  ])('renders the %s chip with its value text and no overlay', (_label, display, text) => {
    const target = mountWithDisplay(display);
    const chip = target.querySelector<HTMLElement>('[data-testid="passband-unknown"]');
    expect(chip).not.toBeNull();
    expect(chip!.dataset.state).toBe(display.state);
    expect(chip!.textContent).toBe(text);
    expect(target.querySelector('.passband-overlay')).toBeNull();
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
  });

  it('renders the not-reported chip and never a fabricated overlay', () => {
    const target = mountWithDisplay({ state: 'unknown', reason: 'not-reported' });
    const chip = target.querySelector<HTMLElement>('[data-testid="passband-unknown"]');
    expect(chip).not.toBeNull();
    expect(chip!.dataset.state).toBe('not-reported');
    expect(chip!.textContent).toBe('The radio does not report a filter width for this mode.');
    expect(target.querySelector('.passband-overlay')).toBeNull();
  });

  it.each([
    ['known', { state: 'known', hz: 2_400, stale: false } as FilterWidthDisplay],
    ['known stale', { state: 'known', hz: 2_400, stale: true } as FilterWidthDisplay],
    ['not-observed', { state: 'unknown', reason: 'not-observed' } as FilterWidthDisplay],
    ['unsupported', { state: 'unsupported' } as FilterWidthDisplay],
    ['absent', null],
  ])('draws NO chip for the %s display', (_label, display) => {
    const target = mountWithDisplay(display);
    expect(target.querySelector('[data-testid="passband-unknown"]')).toBeNull();
  });
});


// MOR-1369 (v3-rework S6b-1) — `hideScopeControls` is a pure pass-through to
// the real (unmocked) SpectrumToolbar; no logic of its own lives here. One
// direct DOM check per direction is enough to prove the wire is connected —
// SpectrumToolbar.component.test.ts owns the exhaustive fact-backed/
// view-option split.
// MOR-2851 — the portrait phone hides the whole toolbar above the panorama;
// every other layout keeps it. Pure suppression: the panorama itself and the
// panel's own behaviour are unchanged.
describe('SpectrumPanel hideToolbar (MOR-2851)', () => {
  it('renders the toolbar by default', () => {
    const target = mountPanel();
    expect(target.querySelector('.spectrum-toolbar')).not.toBeNull();
  });

  it('renders no toolbar with hideToolbar=true, keeping the panorama', () => {
    const target = mountPanel({ hideToolbar: true });
    expect(target.querySelector('.spectrum-toolbar')).toBeNull();
    expect(target.querySelector('.spectrum-split-region')).not.toBeNull();
  });
});

describe('SpectrumPanel hideScopeControls pass-through (MOR-1369, S6b-1)', () => {
  it('omitting the prop keeps the toolbar fact-backed half reachable (default false)', () => {
    const target = mountPanel();
    const holdBtn = Array.from(target.querySelectorAll<HTMLButtonElement>('.toolbar-btn'))
      .find((b) => b.textContent?.trim() === 'HOLD');
    expect(holdBtn).toBeDefined();
  });

  it('forwards hideScopeControls=true to SpectrumToolbar, hiding the fact-backed half', () => {
    const target = mountPanel({ hideScopeControls: true });
    const buttons = Array.from(target.querySelectorAll<HTMLButtonElement>('.toolbar-btn'));
    const labels = buttons.map((b) => b.textContent?.trim());
    expect(labels).not.toContain('HOLD');
    // the view-options half is unaffected by the forwarded prop
    expect(labels).toContain('AVG');
    expect(labels).toContain('PEAK');
  });
});

// MOR-1456 — the "Go to Waterfall" (`g w`) keyboard shortcut. Neither the
// spectrum `<canvas>` nor the waterfall `<canvas>` (`WaterfallCanvas.svelte`)
// is natively focusable, and `ScopeDisplaySurface.svelte` (the semantic
// scope-display readout) is a bare readout with ZERO focusable elements by
// construction (MOR-1069) — the panel root's own `data-waterfall`/
// `tabindex="-1"` is the one stable anchor `focus_target` can resolve to.
// Lives here, not alongside the other `focus_target` shortcuts in
// `panel-commands/__tests__/focus-target-resolution.component.test.ts`,
// because only THIS file already carries the canvas/ResizeObserver/rAf
// mocking a real `SpectrumPanel` mount needs.
describe('"waterfall" focus_target shortcut resolves to the real SpectrumPanel root (MOR-1456)', () => {
  it('"g w" focuses the spectrum panel root', async () => {
    const { makeKeyboardHandlers } = await import('$lib/runtime/commands/panel-commands');
    const target = mountPanel();
    const root = target.querySelector('[data-waterfall]');
    expect(root).not.toBeNull();

    makeKeyboardHandlers().dispatch({ action: 'focus_target', params: { target: 'waterfall' } });

    expect(document.activeElement).toBe(root);
  });
});

type ScopeStatusProbe = Parameters<typeof deriveScopeIndicatorState>[0];

function scopeStatus(
  overrides: Partial<ScopeStatusProbe> = {},
): ScopeStatusProbe {
  return {
    source: 'hardware',
    available: true,
    resourceSelected: true,
    demand: 1,
    lifecycle: 'streaming',
    transport: 'connected',
    frameSeen: true,
    ...overrides,
  };
}

describe('StatusBar default scope status consumption', () => {
  it('uses only the canonical runtime default and removes the legacy reader', () => {
    expect(statusBarSource).toContain('runtime.defaultScopeStatus');
    expect(statusBarSource).not.toContain('isScopeConnected');
    expect(statusBarSource).not.toContain('hardwareScopeConnected');
    expect(statusBarSource).not.toContain('audioScopeFrame');
  });

  it.each([
    ['power-off override', scopeStatus(), true, 'disconnected'],
    ['power-off precedes inactive facts', scopeStatus({ source: null, demand: 0 }), true, 'disconnected'],
    ['no default source', scopeStatus({ source: null }), false, 'inactive'],
    ['unavailable default', scopeStatus({ available: false }), false, 'inactive'],
    ['unselected resource', scopeStatus({ resourceSelected: false }), false, 'inactive'],
    ['zero demand', scopeStatus({ demand: 0 }), false, 'inactive'],
    ['starting host', scopeStatus({ lifecycle: 'starting', transport: 'disconnected', frameSeen: false }), false, 'starting'],
    ['connecting transport', scopeStatus({ transport: 'connecting', frameSeen: false }), false, 'connecting'],
    ['reconnecting transport', scopeStatus({ transport: 'reconnecting', frameSeen: false }), false, 'reconnecting'],
    ['waiting for current frame', scopeStatus({ frameSeen: false }), false, 'waiting'],
    ['failed host under demand', scopeStatus({ lifecycle: 'failed' }), false, 'failed'],
    ['disconnected transport under demand', scopeStatus({ transport: 'disconnected', frameSeen: false }), false, 'disconnected'],
    ['healthy hardware default', scopeStatus(), false, 'connected'],
    ['healthy audio default uses identical facts', scopeStatus({ source: 'audio_fft' }), false, 'connected'],
    ['non-streaming lifecycle is not green', scopeStatus({ lifecycle: 'inactive' }), false, 'inactive'],
  ] as const)('%s maps to %s', (_label, status, poweredOff, expected) => {
    expect(deriveScopeIndicatorState(status, poweredOff)).toBe(expected);
  });

  it.each([
    ['inactive', 'neutral'],
    ['starting', 'yellow'],
    ['connecting', 'yellow'],
    ['waiting', 'yellow'],
    ['reconnecting', 'yellow'],
    ['failed', 'red'],
    ['disconnected', 'red'],
    ['connected', 'green'],
  ] as const)('%s uses the %s tone', (state, expected) => {
    expect(indicatorTone(state)).toBe(expected);
  });
});


describe('opaque semantic scope snippet forwarding (MOR-2358)', () => {
  const scopeControls = createRawSnippet(() => ({ render: () => '<div data-testid="hosted-scope-probe">Semantic scope probe</div>' }));
  it('renders the opaque snippet once inside the hardware toolbar', () => {
    const target = mountPanel({ hideScopeControls: true, scopeControls });
    expect(target.querySelectorAll('[data-testid="hosted-scope-probe"]')).toHaveLength(1);
    expect(target.querySelector('[data-testid="hosted-scope-probe"]')?.closest('.spectrum-toolbar')).not.toBeNull();
    expect(target.querySelector('.settings-group')).toBeNull();
  });
  it('keeps audio FFT source label and Viewer without rendering the hardware snippet', () => {
    runtimeHarness.state.currentCaps = { scopeSource: 'audio_fft' };
    const target = mountPanel({ hideScopeControls: true, scopeControls });
    expect(target.querySelector('[data-testid="hosted-scope-probe"]')).toBeNull();
    expect(target.querySelector('.spectrum-toolbar')).toBeNull();
    expect(target.querySelector('.audio-source-label')?.textContent).toContain('Audio FFT · AF');
    // Audio FFT keeps no carrier reference at all (MOR-2464 ruling).
    expect(target.querySelector('.tune-line')).toBeNull();
    const viewer = target.querySelector<HTMLButtonElement>('[aria-label="Scope viewer"]')!;
    expect(viewer.textContent).toContain('Viewer ON'); viewer.click(); flushSync(); expect(viewer.textContent).toContain('Viewer OFF');
    expect(streamSubscriptions.hardware).not.toHaveBeenCalled();
  });
});

describe('SDR scope source routing (MOR-3158)', () => {
  // The public `sdr` leaf is the generated `SdrStatusPublic` contract
  // (MOR-3201); it rides `currentState` like every other raw field.
  function sdrLeaf(overrides: Record<string, unknown> = {}) {
    return Object.freeze({
      state: 'streaming', device: 'rtlsdr=0', sampleRateHz: 2_400_000,
      spanHz: 2_000_000, txFrozen: false, overflowCount: 0, lastError: null,
      ...overrides,
    });
  }
  function selectSdrSource(sdr: unknown = sdrLeaf()): void {
    runtimeHarness.state.currentCaps = Object.freeze({ scopeSource: 'sdr' });
    runtimeHarness.state.currentState = Object.freeze({
      source: 'test-state', providerGeneration: 17, active: 'MAIN', sdr,
    });
    refreshSpectrumAuthority();
  }
  function replaceSdrLeaf(sdr: unknown): void {
    runtimeHarness.state.currentState = Object.freeze({
      ...(runtimeHarness.state.currentState as Record<string, unknown>), sdr,
    });
    refreshSpectrumAuthority();
  }

  describe('typed SDR status overlays (MOR-5509)', () => {
    beforeEach(() => { runtimeHarness.state.mockScopeFrameLive = false; });
    afterEach(() => { setLocale('en-US'); });

    for (const [locale, catalog] of [['en-US', enUS], ['ja-JP', jaJP], ['ru-RU', ruRU]] as const) {
      const reasons = Object.entries(catalog).filter(([key]) => key.startsWith('core.overlay.sdrReason.'));
      it.each(reasons)(`${locale} maps %s to its localized message`, (key, message) => {
        setLocale(locale);
        const reasonCode = key.split('.').at(-1);
        selectSdrSource(sdrLeaf({ state: reasonCode === 'invalid_setting' ? 'error' : 'reconnecting', reasonCode,
          lastError: 'SUPPORT-ONLY DETAIL' }));
        const target = mountPanel();
        expect(target.querySelector('[data-testid="scope-sdr-reason-overlay"]')?.textContent).toBe(message);
        expect(target.textContent).not.toContain('SUPPORT-ONLY DETAIL');
      });
    }

    it.each([
      ['starting', 'scope-sdr-starting-overlay', 'SDR starting…'],
      ['reconnecting', 'scope-sdr-reconnecting-overlay', 'SDR reconnecting device…'],
    ])('shows %s when the device is silent and the transport is up', (state, testId, message) => {
      selectSdrSource(sdrLeaf({ state, reasonCode: null }));
      const target = mountPanel();
      expect(target.querySelector(`[data-testid="${testId}"]`)?.textContent).toBe(message);
      expect(target.textContent).not.toContain('Scope disconnected');
    });

    it('keeps unfamiliar codes visible with a neutral fallback', () => {
      selectSdrSource(sdrLeaf({ state: 'starting', reasonCode: 'future_failure' }));
      const target = mountPanel();
      expect(target.querySelector('[data-testid="scope-sdr-reason-overlay"]')?.textContent)
        .toBe(enUS['core.overlay.sdrUnavailable']);
    });

    it('does not call a silent SDR stream a transport loss while its channel is up', () => {
      selectSdrSource(sdrLeaf({ state: 'streaming', reasonCode: null }));
      const target = mountPanel();
      expect(target.textContent).not.toContain(enUS['core.overlay.scopeDisconnected']);
    });

    // Replay of the recorded placement statuses (see the file header): the
    // Python journey produced these `sdr` documents through the real control
    // channel; the panel renders the same overlays from them.
    it.each([
      ['out_of_range', 'core.overlay.sdrFrequencyOutOfRange'],
      ['retuning', 'core.overlay.sdrRetuning'],
      ['timeout', 'core.overlay.sdrRetuneTimeout'],
    ] as const)('renders the placement overlay for the recorded %s document', (name, key) => {
      selectSdrSource(structuredClone(sdrPlacementDocuments[name]));
      const target = mountPanel();
      expect(target.querySelector('.spectrum-area .scope-disconnected-overlay[role="status"]')?.textContent)
        .toBe(enUS[key]);
    });

    // Replay of the recorded provider-failure transition (see the file
    // header): the Python journey drove a failing IQ provider through the
    // real control channel while the retune was still stuck, so the reason
    // arrives on top of the recorded timeout and the recorded recovery
    // clears both.
    it('shows the provider failure over a stuck retune timeout and recovers', () => {
      selectSdrSource(structuredClone(sdrPlacementDocuments.timeout));
      const target = mountPanel();
      expect(target.querySelector('.spectrum-area .scope-disconnected-overlay[role="status"]')?.textContent)
        .toBe(enUS['core.overlay.sdrRetuneTimeout']);
      replaceSdrLeaf(structuredClone(sdrPlacementDocuments.provider_failure));
      flushSync();
      expect(target.querySelector('[data-testid="scope-sdr-reason-overlay"]')?.textContent)
        .toBe(enUS['core.overlay.sdrReason.remote_connection_refused']);
      expect(target.textContent).not.toContain(enUS['core.overlay.sdrRetuneTimeout']);
      replaceSdrLeaf(structuredClone(sdrPlacementDocuments.recovery));
      flushSync();
      expect(target.querySelector('[data-testid="scope-sdr-reason-overlay"]')).toBeNull();
      expect(target.querySelector('.spectrum-area .scope-disconnected-overlay')).toBeNull();
    });

    it('shows no placement overlay for the recorded recovery document', () => {
      selectSdrSource(structuredClone(sdrPlacementDocuments.recovery));
      const target = mountPanel();
      const keys = ['core.overlay.sdrFrequencyOutOfRange', 'core.overlay.sdrRetuning',
        'core.overlay.sdrRetuneTimeout'] as const;
      for (const key of keys) expect(target.textContent).not.toContain(enUS[key]);
    });

    it.each(['starting', 'reconnecting'])('prioritizes transport loss over an SDR reason and %s', (state) => {
      selectSdrSource(sdrLeaf({ state, reasonCode: 'no_device' }));
      runtimeHarness.state.mockScopeConnected = false;
      const target = mountPanel();
      expect(target.querySelector('.scope-disconnected-overlay')?.textContent).toBe(enUS['core.overlay.scopeDisconnected']);
      expect(target.querySelector('[data-testid="scope-sdr-reason-overlay"]')).toBeNull();
    });

    it('never interprets support text or a radio menu as an SDR banner', () => {
      selectSdrSource(sdrLeaf({ state: 'starting', lastError: 'device busy', reasonCode: null }));
      runtimeHarness.state.currentRadioHealth = {
        serverReachable: true, radioLink: 'connected', readiness: 'ready', likelyCause: 'unknown',
        sinceMs: 0, lastError: null, scopeHidden: true,
      };
      const target = mountPanel();
      expect(target.querySelector('[data-testid="scope-hidden-overlay"]')).toBeNull();
      expect(target.querySelector('[data-testid="scope-sdr-starting-overlay"]')).not.toBeNull();
    });

    it('clears the reason banner when live SDR frames arrive', () => {
      selectSdrSource(sdrLeaf({ reasonCode: 'stream_stalled' }));
      const target = mountPanel();
      expect(target.querySelector('[data-testid="scope-sdr-reason-overlay"]')).not.toBeNull();
      runtimeHarness.state.mockScopeFrameLive = true;
      emitFrame();
      expect(target.querySelector('.scope-disconnected-overlay')).toBeNull();
    });

    it.each(['radio', 'audio_fft'] as const)('leaves %s overlay behavior unchanged despite SDR status', (sourceId) => {
      selectSdrSource(sdrLeaf({ state: 'starting', reasonCode: 'no_device' }));
      runtimeHarness.state.currentCaps = validateCapabilities({ ...IC7300_CAPABILITIES,
        scopeSource: sourceId === 'radio' ? 'hardware' : 'audio_fft',
        scopeSources: [sourceId], scopeDefaultSourceId: sourceId });
      runtimeHarness.state.mockScopeConnected = false;
      const target = mountPanel();
      expect(target.querySelector('[data-testid="scope-sdr-reason-overlay"]')).toBeNull();
      expect(target.querySelector('[data-testid="scope-sdr-starting-overlay"]')).toBeNull();
      if (sourceId === 'radio') {
        expect(target.querySelector('.scope-disconnected-overlay')?.textContent).toBe(enUS['core.overlay.scopeDisconnected']);
      } else {
        expect(target.querySelector('.scope-disconnected-overlay')).toBeNull();
      }
    });
  });

  it('routes the SDR source over the hardware path and mounts only the badge', () => {
    selectSdrSource();
    const target = mountPanel();
    // Hardware transport routing: the IQ-derived ScopeFrames arrive on the
    // hardware channel with its leases (MOR-3158 contract assumption).
    expect(harnessChannels.scope?.connect).toHaveBeenCalledOnce();
    expect(streamSubscriptions.hardware).toHaveBeenCalledTimes(1);
    expect(streamSubscriptions.audio_fft).not.toHaveBeenCalled();
    expect(mockRuntime.acquireHardwareScope).toHaveBeenCalledOnce();
    expect(target.querySelector('.audio-source-label')).toBeNull();
    expect(target.querySelector('.spectrum-toolbar')).not.toBeNull();
    const badge = target.querySelector<HTMLElement>('[data-testid="scope-source-badge"]')!;
    expect(badge).not.toBeNull();
    expect(badge.closest('.spectrum-toolbar')).not.toBeNull();
    expect(badge.dataset.source).toBe('sdr');
    expect(badge.dataset.sdrState).toBe('streaming');
    expect(badge.dataset.tone).toBe('green');
    // A single advertised source renders no selector.
    expect(target.querySelector('[data-testid="scope-source-selector"]')).toBeNull();
    // RF geometry like the hardware path: an axis appears with the frame.
    expect(target.querySelector('.freq-axis')).toBeNull();
    emitFrame();
    expect(target.querySelector('.freq-axis')).not.toBeNull();
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
  });

  it('keeps the fixed level mapping on an SDR scope without native scope capability', async () => {
    selectSdrSource();
    runtimeHarness.state.currentCaps = { scopeSource: 'sdr', scope: false };
    const capability = vi.mocked(hasCapability);
    const original = capability.getMockImplementation()!;
    const update = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
    try {
      capability.mockReturnValue(false);
      const target = mountPanel();
      harnessChannels.scope.fire(new Uint8Array(scopeWire({ source: 'iq_fft', sourceId: 'iq_fft', receiver: null,
        viewStartHz: 14_000_000, viewEndHz: 14_100_000, seq: 1, pixels: new Uint8Array([20, 20, 160]),
        extension: [{ type: 0x01, levels: { levelMax: 160, dbFloor: -120, dbPerStep: 0.5 } }] })));
      flushSync(); await flushWaterfallPaint();
      expect(target.querySelector('[data-testid="scope-auto-floor-toggle"]')).toBeNull();
      expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ autoFloor: false, refLevel: 0, sampleAmplitudeMax: 160 });
    } finally {
      capability.mockImplementation(original);
      update.mockRestore();
    }
  });

  it('renders an uncoloured badge and no TX hold while the sdr leaf is absent', () => {
    runtimeHarness.state.currentCaps = Object.freeze({ scopeSource: 'sdr' });
    runtimeHarness.state.currentState = Object.freeze({
      source: 'test-state', providerGeneration: 17, active: 'MAIN',
    });
    const target = mountPanel();
    const badge = target.querySelector<HTMLElement>('[data-testid="scope-source-badge"]')!;
    expect(badge.dataset.tone).toBe('neutral');
    expect(badge.dataset.sdrState).toBeUndefined();
    expect(badge.title).toBe('Scope source: SDR');
    expect(target.querySelector('[data-testid="sdr-tx-frozen"]')).toBeNull();
  });

  it('keeps the layout status indicator and adds the selector beside the badge when another source is advertised', () => {
    const statusProbe = createRawSnippet(() => ({ render: () => '<span data-testid="status-probe"></span>' }));
    runtimeHarness.state.currentCaps = Object.freeze({
      scopeSource: 'sdr', scope: true, audioFftAvailable: true,
    });
    runtimeHarness.state.currentState = Object.freeze({
      source: 'test-state', providerGeneration: 17, active: 'MAIN', sdr: sdrLeaf(),
    });
    const target = mountPanel({ scopeStatusIndicator: statusProbe });
    expect(target.querySelector('[data-testid="status-probe"]')?.closest('.spectrum-toolbar')).not.toBeNull();
    const selector = target.querySelector<HTMLElement>('[data-testid="scope-source-selector"]')!;
    expect(selector).not.toBeNull();
    const keys = [...selector.querySelectorAll<HTMLElement>('.scope-source-key')];
    expect(keys.map((key) => key.dataset.source)).toEqual(['hardware', 'audio_fft', 'sdr']);
    expect(keys.map((key) => key.textContent)).toEqual(['RIG', 'AUDIO', 'SDR']);
    expect(keys.at(-1)!.dataset.active).toBe('true');
    expect(selector.contains(target.querySelector('[data-testid="scope-source-badge"]'))).toBe(false);
  });

  it('colours the badge by the SDR state and carries lastError in its tooltip', () => {
    selectSdrSource(sdrLeaf({ state: 'error', lastError: 'SoapySDR: device busy' }));
    const target = mountPanel();
    const badge = target.querySelector<HTMLElement>('[data-testid="scope-source-badge"]')!;
    expect(badge.dataset.tone).toBe('red');
    expect(badge.dataset.sdrState).toBe('error');
    expect(badge.title).toBe('Scope source: SDR error — SoapySDR: device busy');
    replaceSdrLeaf(sdrLeaf({ state: 'reconnecting', lastError: null }));
    flushSync();
    expect(badge.dataset.tone).toBe('yellow');
    expect(badge.dataset.sdrState).toBe('reconnecting');
  });

  it('tunes a below-threshold SDR-frame click to the clicked RF frequency through the existing VFO intent', () => {
    selectSdrSource();
    const target = mountPanel();
    emitFrame();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 30, 100);
    pointer(spectrum, 'pointerup', 30, 104);
    // 104/200 of the 100 kHz SDR frame span → 14_052_000 snapped to the
    // 1 kHz step — the same set_frequency seam the hardware path uses.
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_052_000, 0);
  });

  it('holds the waterfall under the TX marker while sdr.txFrozen and resumes on release', async () => {
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    let clock = 0;
    const nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => clock);
    try {
      selectSdrSource();
      const target = mountPanel();
      emitFrame(); await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(1);
      expect(target.querySelector('[data-testid="sdr-tx-frozen"]')).toBeNull();
      replaceSdrLeaf(sdrLeaf({ txFrozen: true }));
      flushSync();
      const marker = target.querySelector<HTMLElement>('[data-testid="sdr-tx-frozen"]')!;
      expect(marker).not.toBeNull();
      expect(marker.closest('.waterfall-history')).not.toBeNull();
      clock += 1; emitFrame({ outOfRange: true });
      clock += 1; emitFrame({ outOfRange: true });
      await flushWaterfallPaint();
      // Frozen: no new row scrolls — the last pre-TX panorama stays.
      expect(push).toHaveBeenCalledTimes(1);
      expect(target.querySelector('[data-testid="scope-out-of-range"]')).toBeNull();
      expect(target.querySelector<HTMLElement>('.waterfall-history')!.style.visibility).toBe('visible');
      expect(target.querySelector('.spectrum-area canvas')).not.toBeNull();
      replaceSdrLeaf(sdrLeaf({ txFrozen: false }));
      flushSync();
      expect(target.querySelector('[data-testid="sdr-tx-frozen"]')).toBeNull();
      // Unfrozen: with no spacing-based suppression left at the
      // registration (MOR-4206), painting resumes immediately.
      clock += 83; emitFrame(); await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(2);
      clock += 83; emitFrame(); await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(3);
    } finally {
      nowSpy.mockRestore();
      push.mockRestore();
    }
  });

  it('paints the first live frame after a >3 s delivery silence during a TX freeze', async () => {
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    let clock = 0;
    const nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => clock);
    try {
      selectSdrSource();
      const target = mountPanel();
      emitFrame(); await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(1);
      // TX freeze with a silent source: deliveries stop during the freeze,
      // and with no skip-window suppression left at the registration
      // (MOR-4206) the 4 s silence costs no live rows afterwards.
      replaceSdrLeaf(sdrLeaf({ txFrozen: true }));
      flushSync();
      expect(target.querySelector('[data-testid="sdr-tx-frozen"]')).not.toBeNull();
      clock += 4_000;
      replaceSdrLeaf(sdrLeaf({ txFrozen: false }));
      flushSync();
      expect(target.querySelector('[data-testid="sdr-tx-frozen"]')).toBeNull();
      // The first live frame after the freeze paints immediately — no
      // multi-row suppression after a normal silence — and painting
      // continues.
      clock += 83; emitFrame(); await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(2);
      clock += 83; emitFrame(); await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(3);
    } finally {
      nowSpy.mockRestore();
      push.mockRestore();
    }
  });

  it('paints burst-spaced live frames after a long flowing TX freeze (MOR-4206)', async () => {
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    let clock = 0;
    const nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => clock);
    try {
      selectSdrSource();
      const target = mountPanel();
      emitFrame(); await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(1);
      clock += 83; emitFrame(); await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(2);
      replaceSdrLeaf(sdrLeaf({ txFrozen: true }));
      flushSync();
      expect(target.querySelector('[data-testid="sdr-tx-frozen"]')).not.toBeNull();
      // Flowing freeze: the SDR keeps delivering through the freeze at its
      // production cadence (fps=20 → 50 ms) for 82 frames = 4.1 s. Every
      // frozen delivery is withheld from the waterfall (MOR-3158).
      for (let i = 0; i < 82; i += 1) {
        clock += 50; emitFrame();
      }
      await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(2);
      replaceSdrLeaf(sdrLeaf({ txFrozen: false }));
      flushSync();
      expect(target.querySelector('[data-testid="sdr-tx-frozen"]')).toBeNull();
      // Live deliveries right after unfreeze can batch tightly. With
      // backlog handling consolidated into the rAF pump there is no
      // spacing-based suppression left at the registration, so every
      // burst-spaced live frame paints in its own animation frame.
      for (let i = 0; i < 5; i += 1) {
        clock += 1; emitFrame(); await flushWaterfallPaint();
      }
      expect(push).toHaveBeenCalledTimes(7);
      clock += 83; emitFrame(); await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(8);
    } finally {
      nowSpy.mockRestore();
      push.mockRestore();
    }
  });

  it('keeps retained binary OOR pixels live under TX freeze but clears an empty OOR before recovery', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    selectSdrSource();
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    const target = mountPanel();
    emitFrame({ pixels: new Uint8Array([10, 80]), sequence: 1 });
    await flushWaterfallPaint();
    expect(push).toHaveBeenCalledTimes(1);
    expect(target.querySelector('.spectrum-area canvas')).not.toBeNull();
    replaceSdrLeaf(sdrLeaf({ txFrozen: true })); flushSync();
    emitFrame({ pixels: new Uint8Array([10, 80]), sequence: 2, outOfRange: true });
    await flushWaterfallPaint();
    expect([...spectrumRendererHarness.render.mock.calls.at(-1)![1]]).toEqual([10, 80]);
    expect(target.querySelector('.spectrum-area canvas')).not.toBeNull();
    expect(target.querySelector('.scope-hatch[data-reason="outOfRange"]')).toBeNull();
    expect(target.querySelector('[data-testid="scope-out-of-range"]')).toBeNull();
    expect(target.querySelector('.scope-disconnected-overlay')).toBeNull();
    expect(push).toHaveBeenCalledTimes(1);
    const renders = spectrumRendererHarness.render.mock.calls.length;
    emitFrame({ pixels: new Uint8Array(0), sequence: 3, outOfRange: true });
    await flushWaterfallPaint();
    expect(target.querySelector('[data-testid="scope-out-of-range"]')).not.toBeNull();
    expect(target.querySelector('.spectrum-area canvas')).toBeNull();
    expect(spectrumRendererHarness.render).toHaveBeenCalledTimes(renders);
    expect(push).toHaveBeenCalledTimes(1);
    replaceSdrLeaf(sdrLeaf({ txFrozen: false })); flushSync();
    emitFrame({ pixels: new Uint8Array([1, 2, 3]), sequence: 4 });
    await flushWaterfallPaint();
    expect([...spectrumRendererHarness.render.mock.calls.at(-1)![1]]).toEqual([1, 2, 3]);
    expect(target.querySelector('.spectrum-area canvas')).not.toBeNull();
    expect(target.querySelector('.scope-hatch[data-reason="outOfRange"]')).toBeNull();
    expect(target.querySelector('.scope-disconnected-overlay')).toBeNull();
    expect(push).toHaveBeenCalledTimes(2);
  });

  it('holds managed waterfall pushes under the TX marker too', async () => {
    function sdrProjection(sequence: number, outOfRange = false) {
      emitFrame({
        startFreq: 14_000_000, endFreq: 14_100_000, sequence,
        outOfRange, pixels: new Uint8Array([0, 128, 255]),
      });
      return Object.freeze({ state: 'current' as const, tuple: Object.freeze({
        frequencyHz: 14_050_250, mode: 'USB', widthHz: 2_400, shiftHz: 0, shift: { kind: 'none' as const },
        frameMode: 0, startHz: 14_000_000, endHz: 14_100_000 }) });
    }
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    let clock = 0;
    const nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => clock);
    try {
      selectSdrSource();
      harnessLeases.push(mockRuntime.acquireHardwareScope());
      const props = new SvelteMap<string, unknown>([['projection',
        Object.freeze({ state: 'unknown', reason: 'not-observed' })]]);
      const target = mountPanel({
        get scopeRegion() {
          return Object.freeze({ passband: props.get('projection'),
            demanded: true, setDemand: () => {} });
        },
        scopeDemanded: true,
      });
      props.set('projection', sdrProjection(1));
      await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(1);
      // The first delivered frame paints (fresh gate) and the next
      // live-spaced one latches steady painting.
      for (let sequence = 2; sequence <= 6; sequence += 1) {
        clock += 83;
        props.set('projection', sdrProjection(sequence)); flushSync();
        await flushWaterfallPaint();
      }
      expect(push).toHaveBeenCalledTimes(6);
      replaceSdrLeaf(sdrLeaf({ txFrozen: true }));
      flushSync();
      expect(target.querySelector('[data-testid="sdr-tx-frozen"]')).not.toBeNull();
      clock += 83;
      props.set('projection', sdrProjection(7, true)); flushSync();
      await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(6);
      expect(target.querySelector('[data-testid="scope-out-of-range"]')).toBeNull();
      expect(target.querySelector<HTMLElement>('.waterfall-history')!.style.visibility).toBe('visible');
      expect(target.querySelector('.spectrum-area canvas')).not.toBeNull();
      replaceSdrLeaf(sdrLeaf({ txFrozen: false }));
      flushSync();
      clock += 83;
      props.set('projection', sdrProjection(8)); flushSync();
      await flushWaterfallPaint();
      expect(push).toHaveBeenCalledTimes(7);
    } finally {
      nowSpy.mockRestore();
      push.mockRestore();
    }
  });
});

it('hides the unmanaged passband during frame silence even with current radio controls', async () => {
  vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
  try {
    authorityHarness.state.current = authority();
    const target = mountPanel();
    const overlay = () => target.querySelector('.passband-overlay');
    emitFrame();
    await vi.advanceTimersByTimeAsync(499);
    expect(overlay()).not.toBeNull();

    await vi.advanceTimersByTimeAsync(1);
    flushSync();
    expect(target.querySelector('.scope-waiting-dot')).not.toBeNull();
    expect(overlay()).toBeNull();

    emitFrame({ sequence: 2 });
    await vi.advanceTimersByTimeAsync(1);
    expect(target.querySelector('.scope-waiting-dot')).toBeNull();
    expect(overlay()).not.toBeNull();
  } finally { vi.useRealTimers(); }
});

describe('managed scope projection (MOR-2367)', () => {
  // MOR-4270: the managed region carries the passband display; frames and
  // geometry come from the shared stream (emitFrame drives the fake
  // channel) and the 'projection gap' is frame silence (health frameLive
  // forced false), exactly the observation the old null projection modelled.
  function passband(state: 'current' | 'stale' | 'unknown' | 'unsupported' = 'current', frameMode = 0) {
    return state === 'current' || state === 'stale'
      ? Object.freeze({ state, tuple: Object.freeze({ frequencyHz: 14_050_250, mode: 'USB',
        widthHz: 2_400, shiftHz: 0, shift: { kind: 'none' as const }, frameMode, startHz: 14_000_000, endHz: 14_100_000 }) })
      : Object.freeze({ state, reason: 'not-observed' });
  }
  function projection(state: 'current' | 'stale' | 'unknown' | 'unsupported' = 'current', frameMode = 0) {
    return passband(state, frameMode);
  }
  // MOR-2464: the static CENTER reference must appear in BOTH the spectrum
  // area and over the waterfall — asserted together, never via one generic
  // `.tune-line` query.
  function expectCenterReference(target: HTMLElement, present: boolean): void {
    const refs = target.querySelectorAll('.spectrum-area .tune-line, .waterfall-content .tune-line');
    if (present) {
      expect(refs).toHaveLength(2);
      refs.forEach((el) => expect((el as HTMLElement).style.left).toBe('50%'));
    } else {
      expect(refs).toHaveLength(0);
    }
  }
  function managed(initial: ScopePassbandDisplay | null | undefined, frame?: EmitOverrides) {
    // The wiring's managed lease, stood in for by the harness: frames must
    // flow through the shared stream exactly as they do under SRS.
    harnessLeases.push(sharedLeaseAcquisitions());
    const props = new SvelteMap<string, unknown>([['projection', initial], ['demanded', true]]);
    const onScopeDemandChange = vi.fn((enabled: boolean) => props.set('demanded', enabled));
    const target = mountPanel({
      get scopeRegion() {
        return props.get('projection') === null ? Object.freeze({
          passband: Object.freeze({ state: 'unknown', reason: 'not-observed' }),
          demanded: props.get('demanded') as boolean,
          setDemand: onScopeDemandChange,
        }) : Object.freeze({
          passband: props.get('projection'),
          demanded: props.get('demanded') as boolean,
          setDemand: onScopeDemandChange,
        });
      },
      get scopeDemanded() { return props.get('demanded') as boolean; }, onScopeDemandChange,
    });
    emitFrame(frame);
    return { target, props, onScopeDemandChange };
  }

  it.each([
    { mode: 'USB', innerHz: 300, outerHz: -200, lowHz: 600, highHz: 2500, handlePct: 52.5, dragPx: 0.5, expectedWidthHz: 2900 },
    { mode: 'USB', innerHz: -200, outerHz: 300, lowHz: 600, highHz: 2500, handlePct: 52.5, dragPx: 0.5, expectedWidthHz: 2900 },
    { mode: 'DATA-U', innerHz: 300, outerHz: -200, lowHz: 600, highHz: 2500, handlePct: 52.5, dragPx: 0.5, expectedWidthHz: 2900 },
    { mode: 'DATA-L', innerHz: 300, outerHz: -200, lowHz: -2500, highHz: -600, handlePct: 47.5, dragPx: -0.5, expectedWidthHz: 2900 },
    { mode: 'DATA-L', innerHz: -200, outerHz: 300, lowHz: -2500, highHz: -600, handlePct: 47.5, dragPx: 0.5, expectedWidthHz: 1900 },
    { mode: 'DATA-L', innerHz: 300, outerHz: 300, lowHz: -3000, highHz: -600, handlePct: 47, dragPx: -0.5, expectedWidthHz: 2900 },
    { mode: 'DATA-L', innerHz: 300, outerHz: 300, lowHz: -3000, highHz: -600, handlePct: 47, dragPx: 0.5, expectedWidthHz: 1900 },
    { mode: 'AM', innerHz: 300, outerHz: -200, lowHz: -900, highHz: 1000, handlePct: 51, dragPx: 0.5, expectedWidthHz: 2900 },
    { mode: 'CW', innerHz: -200, outerHz: 300, lowHz: -900, highHz: 1000, handlePct: 51, dragPx: -0.5, expectedWidthHz: 1900 },
    { mode: 'RTTY', innerHz: 300, outerHz: -200, lowHz: -900, highHz: 1000, handlePct: 51, dragPx: 0.5, expectedWidthHz: 2900 },
  ])('tracks the dragged $mode twin-PBT edge (inner $innerHz Hz, outer $outerHz Hz, delta $dragPx px)', async ({
    mode, innerHz, outerHz, lowHz, highHz, handlePct, dragPx, expectedWidthHz,
  }) => {
    const geometry = await import('../passband-geometry');
    const actual = await vi.importActual<typeof import('../passband-geometry')>('../passband-geometry');
    const project = vi.mocked(geometry.getPassbandGeometry);
    const previous = project.getMockImplementation()!;
    const passband = await vi.importActual<typeof import('$lib/radio/passband')>('$lib/radio/passband');
    const previousWidth = passbandHarness.getFilterWidthFromRightEdgeHz.getMockImplementation()!;
    project.mockImplementation(actual.getPassbandGeometry);
    passbandHarness.getFilterWidthFromRightEdgeHz.mockImplementation(passband.getFilterWidthFromRightEdgeHz);
    try {
      runtimeHarness.state.currentCaps = IC7300_STEPPED_CAPABILITIES;
      const shiftHz = (innerHz + outerHz) / 2;
      authorityHarness.state.current = authority({ mode, ifShiftHz: shiftHz, pbtInnerHz: innerHz, pbtOuterHz: outerHz });
      const { target } = managed({ state: 'current', tuple: {
        frequencyHz: 14_050_250, mode, widthHz: 2_400, shiftHz,
        shift: { kind: 'twin-pbt', innerHz, outerHz },
        frameMode: 0, startHz: 14_000_000, endHz: 14_100_000,
      } });
      await flushWaterfallPaint();
      const { waterfall } = prepareGeometry(target);
      const overlay = waterfall.querySelector<HTMLElement>('.passband-overlay')!;
      const widthPct = (highHz - lowHz) / 1000;
      expect(Number.parseFloat(overlay.style.left)).toBeCloseTo(50 + lowHz / 1000);
      expect(Number.parseFloat(overlay.style.width)).toBeCloseTo(widthPct);
      expect(spectrumRendererHarness.lastOptions.passband).toMatchObject({ lowHz, highHz });

      const zone = waterfall.querySelector<HTMLElement>('.passband-resize-zone')!;
      expect(Number.parseFloat(zone.style.left)).toBeCloseTo(handlePct);
      const startX = handlePct * 2 + 2;
      const draggedHandlePct = handlePct + dragPx / 2;
      const resizedWidthPct = widthPct + (expectedWidthHz - 2400) / 1000;
      pointer(zone, 'pointerdown', 84, startX);
      pointer(waterfall, 'pointermove', 84, startX + dragPx);
      expect(Number.parseFloat(overlay.style.width)).toBeCloseTo(resizedWidthPct);
      expect(Number.parseFloat(zone.style.left)).toBeCloseTo(draggedHandlePct);
      pointer(waterfall, 'pointerup', 84, startX + dragPx);
      expect(handlerHarness.filter.onFilterWidthCommit).toHaveBeenCalledExactlyOnceWith(expectedWidthHz, 0, 17);
      setFilterWidthLifecycle(pendingFilterWidthLifecycle(expectedWidthHz, 0));
      flushSync();
      expect(Number.parseFloat(overlay.style.width)).toBeCloseTo(resizedWidthPct);
      expect(Number.parseFloat(zone.style.left)).toBeCloseTo(draggedHandlePct);
    } finally {
      project.mockImplementation(previous);
      passbandHarness.getFilterWidthFromRightEdgeHz.mockImplementation(previousWidth);
    }
  });

  it('shows the LSB twin-PBT overlap without a resize handle', async () => {
    runtimeHarness.state.currentCaps = IC7300_STEPPED_CAPABILITIES;
    authorityHarness.state.current = authority({ mode: 'LSB', ifShiftHz: 50, pbtInnerHz: 300, pbtOuterHz: -200 });
    const { target } = managed({ state: 'current', tuple: {
      frequencyHz: 14_050_250, mode: 'LSB', widthHz: 2_400, shiftHz: 50,
      shift: { kind: 'twin-pbt', innerHz: 300, outerHz: -200 },
      frameMode: 0, startHz: 14_000_000, endHz: 14_100_000,
    } });
    await flushWaterfallPaint();

    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
    expect(spectrumRendererHarness.lastOptions.passband).toMatchObject({ lowHz: -2500, highHz: -600 });
  });

  it.each([
    ['USB', [600, 2500]],
    ['LSB', [-2500, -600]],
  ] as const)('draws the same %s Twin PBT overlap in segmentline, panorama and audio scope (MOR-5986)',
    async (mode, expectedEdges) => {
      // This file replaces the geometry with a centring fake; this test needs the real one.
      const actual = await vi.importActual<typeof import('../passband-geometry')>('../passband-geometry');
      const { getPassbandGeometry } = await import('../passband-geometry');
      const fake = vi.mocked(getPassbandGeometry).getMockImplementation()!;
      vi.mocked(getPassbandGeometry).mockImplementation(actual.getPassbandGeometry);
      onTestFinished(() => { vi.mocked(getPassbandGeometry).mockImplementation(fake); });
      const dialHz = 14_074_000;
      const startHz = 14_000_000;
      const endHz = 14_100_000;
      const fixedScopeMode = 1;
      const filterWidth = 2_400;
      const caps = IC7300_STEPPED_CAPABILITIES;
      const state = structuredClone(IC7300_STATE);
      state.scopeControls!.mode = fixedScopeMode;
      const main = state.main;
      Object.assign(main, {
        freqHz: dialHz, mode, filter: 1, dataMode: 0, activeSlot: null, filterWidth,
        pbtInner: 159, pbtOuter: 107,
      });
      const paths = ['main', 'main.freqHz', 'main.mode', 'main.filter', 'main.dataMode',
        'main.filterWidth', 'main.pbtInner', 'main.pbtOuter'];
      for (const path of paths) {
        state.fieldStatus![path] = { storePath: path, observed: true, freshness: 'fresh',
          availability: 'available', lastObservedMonotonic: 10 };
      }
      runtimeHarness.state.currentState = state;
      runtimeHarness.state.currentCaps = caps;
      authorityHarness.state.useProductionSelector = true;

      const { props } = managed(null, { mode: fixedScopeMode, startFreq: startHz, endFreq: endHz });
      const stream = scopeControllerHarness.stream('hardware');
      const { display } = projectScopePassbandDisplay(EMPTY_SCOPE_PASSBAND_DISPLAY, {
        state, caps, selection: { receiver: 'MAIN', slot: 'single' }, session: runtimeHarness.state.currentSession,
        frame: { source: 'radio', receiver: 0, providerGeneration: state.providerGeneration!,
          transportEpoch: stream.sessionEpoch, demanded: true, transport: 'connected',
          geometry: get(stream.geometry), lastFrameHasPixels: stream.lastFrameHasPixels,
          receipt: stream.geometryReceipt },
      });
      expect(display.state).toBe('current');
      props.set('projection', display);

      const lcdTarget = document.createElement('div');
      document.body.append(lcdTarget);
      components.push(mount(PanadapterDisplay, { target: lcdTarget, props: {
        model: { ...projectPeerSplitDisplay(toRadioViewModel(state, caps)!), rfPassband: display },
        scopeStream: stream,
      } }));
      flushSync();
      await flushWaterfallPaint();

      const panorama = spectrumRendererHarness.lastOptions?.passband;
      if (!panorama) throw new Error('SpectrumPanel renderer did not receive a passband');
      const panoramaEdges = [panorama.lowHz, panorama.highHz];

      const plot = lcdTarget.querySelector('[data-testid="lcd-rf-panadapter"]');
      expect(lcdTarget.querySelector('[data-display-slot="selected"][data-column-activity="active"]')).not.toBeNull();
      expect(lcdTarget.querySelectorAll('.filter-envelope')).toHaveLength(2);
      const rectangle = plot?.querySelector('.rf-passband');
      if (!plot || !rectangle) throw new Error('Segmentline did not draw a passband');
      const [plotLeft, , plotWidth] = plot.getAttribute('viewBox')!.split(/\s+/).map(Number);
      const left = Number.parseFloat(rectangle.getAttribute('x')!);
      const right = left + Number.parseFloat(rectangle.getAttribute('width')!);
      const dialOffsetHz = (x: number) => startHz - dialHz + (x - plotLeft) / plotWidth * (endHz - startHz);
      expect(dialOffsetHz(left)).toBeCloseTo(panorama.lowHz, 6);
      expect(dialOffsetHz(right)).toBeCloseTo(panorama.highHz, 6);

      const audio = audioScopeWindow(state, caps);
      if (!audio?.outline) throw new Error('Audio scope projection did not produce a passband');
      // The outline is in audio Hz, so the lower-sideband axis reverses its RF edges.
      const { lowHz, highHz } = audio.outline;
      const audioEdges = audio.lower ? [-highHz, -lowHz] : [lowHz, highHz];
      expect(audioEdges.map(hz => audio.carrierOffsetHz + hz)).toEqual(panoramaEdges);
      expect(panoramaEdges).toEqual(expectedEdges);
      expect(panorama.highHz - panorama.lowHz).toBeLessThan(filterWidth);
    });

  it.each([
    { model: 'IC-9700', mode: 1, startHz: 145_000_000, endHz: 146_000_000, tuneHz: 145_230_500, pct: 23.05 },
    { model: 'IC-7300', mode: 1, startHz: 29_500_000, endHz: 29_700_000, tuneHz: 29_630_000, pct: 65 },
    { model: 'IC-9700', mode: 3, startHz: 145_000_000, endHz: 146_000_000, tuneHz: 145_230_500, pct: 23.05 },
  ] as const)('draws the $model FM carrier in scope mode $mode without a passband tuple (MOR-6004)',
    async ({ model, mode, startHz, endHz, tuneHz, pct }) => {
      const golden = stateWireGoldens[model];
      const caps = validateCapabilities(golden.polledSquelchCapabilities);
      // The dual-receiver producer golden has MAIN frequency/mode and scope
      // observations but no width/PBT evidence. The IC-7300 capture carries
      // receiver-level Selected/Unselected VFO observations without a slot ID.
      const state = structuredClone(model === 'IC-9700'
        ? stateWireGoldens['IC-9700'].allObserved.data as unknown as ServerState : IC7300_STATE);
      state.providerGeneration = caps.providerGeneration as number;
      Object.assign(state.main, { freqHz: tuneHz, mode: 'FM', filter: 2, dataMode: 0 });
      Object.assign(state.scopeControls!, { mode, receiver: 0, dual: false, hold: false });
      const status = state.fieldStatus!;
      // The selected-mode response carries FIL2 and DATA off even when no
      // filter width is observed. Keep the producer's missing width/PBT facts.
      for (const leaf of ['filter', 'dataMode'] as const) {
        status[`main.${leaf}`] = { ...status['main.mode'], storePath: IC7300_STATE.fieldStatus![`main.${leaf}`].storePath };
      }
      runtimeHarness.state.currentCaps = caps;
      runtimeHarness.state.currentState = state;
      authorityHarness.state.useProductionSelector = true;
      expect(toSpectrumAuthority(state, caps)).toMatchObject({
        receiver: 0, frequencyHz: tuneHz, mode: 'FM', filter: 'FIL2',
        scopeControls: { mode: { reading: { status: 'known', value: mode } } },
      });

      const { target, props } = managed(null, { mode, receiver: 0, startFreq: startHz, endFreq: endHz });
      const stream = scopeControllerHarness.stream('hardware');
      const geometry = get(stream.geometry);
      expect(geometry).toMatchObject({ source: 'radio', receiver: 0, mode, view: { startHz, endHz }, hasPixels: true });
      const { display } = projectScopePassbandDisplay(EMPTY_SCOPE_PASSBAND_DISPLAY, {
        state, caps, selection: model === 'IC-9700' ? { receiver: 'MAIN', slot: 'single' } : null,
        session: { state: 'connected', epoch: 1 },
        frame: { source: 'radio', receiver: 0, providerGeneration: state.providerGeneration!,
          demanded: true, transport: 'connected', transportEpoch: stream.sessionEpoch, geometry,
          lastFrameHasPixels: stream.lastFrameHasPixels, receipt: stream.geometryReceipt },
      });
      expect(display).toEqual({ state: 'unknown', reason: model === 'IC-9700' ? 'invalid-observation' : 'identity-unresolved' });
      props.set('projection', display);
      flushSync();

      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions).toMatchObject({
        spanHz: endHz - startHz, centerHz: (startHz + endHz) / 2, panoramaShiftHz: 0,
        scopeMode: 1, showTuneIndicator: true, tuneHz,
      }));
      const line = target.querySelector<HTMLElement>('.waterfall-content .tune-line');
      expect(line).not.toBeNull();
      expect(Number.parseFloat(line!.style.left)).toBeCloseTo(pct);
      expect(target.querySelector('.passband-overlay')).toBeNull();

      runtimeHarness.state.currentState = { ...state, main: { ...state.main, freqHz: endHz + 100 } };
      flushSync();
      expect(target.querySelector('.waterfall-content .tune-line')).toBeNull();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions).toMatchObject({
        showTuneIndicator: false, tuneHz: 0,
      }));
    });

  it('does not paint a managed passband when a FIX-scope requested preset excludes its carrier', async () => {
    const media = window.matchMedia;
    window.matchMedia = vi.fn().mockReturnValue({ matches: true, addEventListener: noop, removeEventListener: noop });
    const presets = await import('$lib/runtime/scope-presets');
    const spy = vi.spyOn(presets, 'scopePresets').mockReturnValue([
      { kind: 'band', label: 'CW segment', view: { startHz: 14_000_000, endHz: 14_040_000 } },
    ]);
    try {
      const current = passband();
      if (!('tuple' in current)) throw new Error('Expected a current passband');
      const { target } = managed(Object.freeze({ ...current, tuple: Object.freeze({ ...current.tuple!, frequencyHz: 14_050_000 }) }));
      // MOR-4387: in CENTER scope a pin retires as soon as the confirmed VFO
      // leaves it, so a preset excluding the carrier is a FIX-scope scenario
      // (the radio owns the fixed window there).
      authorityHarness.state.current = authority({ scopeControls: testScopeControls(1) });
      refreshSpectrumAuthority(); flushSync();
      emitFrame({ mode: 1 });
      target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.click();
      flushSync(); await flushWaterfallPaint();
      const { renderSpectrum } = await vi.importActual<typeof import('$lib/renderers/spectrum-renderer')>('$lib/renderers/spectrum-renderer');
      const fills: string[] = [];
      const ctx = { ...noopCanvas, fillStyle: '', setLineDash: noop, fillRect() { fills.push(this.fillStyle); } };
      const options = spectrumRendererHarness.lastOptions;
      recordCanvasLayers(ctx as unknown as CanvasRenderingContext2D);
      renderSpectrum(ctx as unknown as CanvasRenderingContext2D, new Uint8Array(100).fill(80), 400, 100, options);
      expect(options).toMatchObject({ sampleSpanHz: 100_000, spanHz: 40_000, tuneHz: 0, showTuneIndicator: false });
      expect(fills).not.toContain(options.passbandFillColor);
      expect(target.querySelector('.passband-overlay')).toBeNull();
    } finally { spy.mockRestore(); window.matchMedia = media; }
  });

  /** The managed data-plane gap: transport drops and frames stop flowing. */
  function silenceFrames(): void {
    runtimeHarness.state.mockScopeFrameLive = false;
    harnessChannels.scope?.setState('disconnected');
    flushSync();
  }
  function resumeFrames(): void {
    runtimeHarness.state.mockScopeFrameLive = true;
    harnessChannels.scope?.setState('connected');
    flushSync();
    emitFrame();
  }
  function resumeFramesWith(pixels: Uint8Array): void {
    runtimeHarness.state.mockScopeFrameLive = true;
    harnessChannels.scope?.setState('connected');
    flushSync();
    emitFrame({ pixels });
  }

  it.each((['scope only', 'all CI-V'] as const).flatMap(leg =>
    [500, 2_200, 2_800].map(gap => [leg, gap] as const)))(
    'holds the panorama during a %s gap of %i ms', async (leg, gap) => {
      vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
      const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
      try {
        const receiver = leg === 'all CI-V' ? 1 : 0;
        authorityHarness.state.current = authority({ receiver });
        const { target, props } = managed(projection());
        emitFrame({ receiver, sequence: 2, pixels: new Uint8Array([80, 81]) });
        await vi.advanceTimersByTimeAsync(1);
        const trace = target.querySelector('.spectrum-area canvas');
        const history = target.querySelector<HTMLElement>('.waterfall-history')!;
        expect(trace).not.toBeNull();
        expect(target.querySelector('.passband-overlay')).not.toBeNull();
        expect(push).toHaveBeenCalledTimes(1);
        expect(spectrumRendererHarness.render.mock.lastCall?.[1][0]).toBe(80);

        if (leg === 'all CI-V') {
          props.set('projection', projection('stale'));
          authorityHarness.state.current = null;
          refreshSpectrumAuthority();
        }
        await vi.advanceTimersByTimeAsync(gap - 1);
        flushSync();
        expect(target.querySelector('.scope-waiting-dot')).not.toBeNull();
        expect(target.querySelector('.scope-disconnected-overlay')).toBeNull();
        expect(target.querySelector('.spectrum-area canvas')).toBe(trace);
        expect(history.style.visibility).toBe('visible');
        expect(push).toHaveBeenCalledTimes(1);
        expect(target.querySelector('.passband-overlay')).toBeNull();

        const { spectrum, waterfall } = prepareGeometry(target);
        pointer(spectrum, 'pointerdown', 80, 100);
        pointer(spectrum, 'pointerup', 80, 100);
        pointer(spectrum, 'pointerdown', 81, 100);
        pointer(spectrum, 'pointermove', 81, 140);
        pointer(spectrum, 'pointerup', 81, 140);
        const canvas = waterfall.querySelector('canvas')!;
        pointer(canvas, 'pointerdown', 82, 150);
        pointer(canvas, 'pointerup', 82, 150);
        pointer(canvas, 'pointerdown', 84, 150);
        expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();

        props.set('projection', projection());
        authorityHarness.state.current = authority({ receiver });
        refreshSpectrumAuthority();
        emitFrame({ receiver, sequence: 3, pixels: new Uint8Array([88, 89]) });
        await vi.advanceTimersByTimeAsync(1);
        expect(target.querySelector('.scope-waiting-dot')).toBeNull();
        expect(target.querySelector('.spectrum-area canvas')).toBe(trace);
        expect(history.style.visibility).toBe('visible');
        expect(push).toHaveBeenCalledTimes(2);
        expect(target.querySelector('.passband-overlay')).not.toBeNull();
        expect(push.mock.lastCall?.[0][0]).toBe(88);
        expect(spectrumRendererHarness.render.mock.lastCall?.[1][0]).toBe(88);
        pointer(canvas, 'pointerup', 84, 150);
        expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
        pointer(spectrum, 'pointerdown', 83, 160);
        pointer(spectrum, 'pointerup', 83, 160);
        expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
      } finally { push.mockRestore(); vi.useRealTimers(); }
    },
  );

  it.each([
    ['a pan under way continues through', 'short', true],
    ['a press that has not panned yet is dropped by', 'short', false],
    ['a pan under way is cancelled by', 'long', true],
  ] as const)('MOR-5192: %s a %s frame gap', async (_label, gap, panned) => {
    vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
    try {
      const { target } = managed(projection());
      await vi.advanceTimersByTimeAsync(1);
      const { spectrum } = prepareGeometry(target);
      const tune = handlerHarness.vfo.onFreqChange;
      pointer(spectrum, 'pointerdown', 90, 100);
      if (panned) pointer(spectrum, 'pointermove', 90, 120);
      await vi.advanceTimersByTimeAsync(gap === 'short' ? 600 : 3_500);
      flushSync();
      expect(target.querySelector('.scope-waiting-dot') !== null).toBe(gap === 'short');
      const before = tune.mock.calls.length;
      pointer(spectrum, 'pointermove', 90, 140);
      pointer(spectrum, 'pointerup', 90, 140);
      const after = tune.mock.calls.slice(before);
      if (gap === 'short' && panned) {
        // The move during the wait and the release both reach the radio.
        expect(after.map(call => call[2])).toEqual(['drag', undefined]);
        expect(after[1]![0]).toBe(after[0]![0]);
        expect(after[0]![0]).toBeLessThan(tune.mock.calls[0]![0]);
      } else expect(after).toEqual([]);
    } finally { vi.useRealTimers(); }
  });

  it.each(['3.5 s of silence', 'a new scope session'] as const)('clears held pixels after %s', async boundary => {
    vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
    const clear = vi.spyOn(WaterfallRenderer.prototype, 'clear');
    const draw = vi.spyOn(WaterfallRenderer.prototype, 'draw');
    try {
      const { target } = managed(projection());
      await vi.advanceTimersByTimeAsync(500);
      flushSync();
      expect(target.querySelector('.scope-waiting-dot')).not.toBeNull();
      await vi.advanceTimersByTimeAsync(1);
      const waitingDraws = draw.mock.calls.length;
      if (boundary === 'a new scope session') {
        const channel = harnessChannels.scope!;
        channel.sessionEpoch += 1;
        channel.setState('connected');
      } else await vi.advanceTimersByTimeAsync(3_000);
      flushSync();
      expect(target.querySelector('.scope-waiting-dot')).toBeNull();
      expect(target.querySelector('.spectrum-area canvas')).toBeNull();
      expect(target.querySelector<HTMLElement>('.waterfall-history')?.style.visibility).toBe('hidden');
      expect(target.querySelector('.scope-disconnected-overlay')).not.toBeNull();
      expect(clear).toHaveBeenCalledOnce();
      if (boundary === '3.5 s of silence') expect(draw).toHaveBeenCalledTimes(waitingDraws);
    } finally { draw.mockRestore(); clear.mockRestore(); vi.useRealTimers(); }
  });

  function cleared(target: HTMLElement) {
    // The static CENTER tune-line is deliberately NOT in this list: it is
    // reference-only and survives projection/demand gaps per call-site
    // expectations (MOR-2464 focus-gap fix). The data plane clears.
    for (const selector of ['.spectrum-area canvas', '.freq-axis', '.passband-overlay', '.passband-resize-zone', '.draggable']) {
      expect(target.querySelector(selector), selector).toBeNull();
    }
  }

  it('reports the displayed tuple frame mode and clears it when the tuple retires', () => {
    const { target, props } = managed(projection('current', 1));
    flushSync();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!
      .getAttribute('data-passband-gates')!) as ScopePassbandDiagnostics;
    expect(read().tupleFrameMode).toBe(1);
    props.set('projection', projection('unknown'));
    flushSync();
    expect(read().tupleFrameMode).toBeNull();
  });

  it.each(['managed', 'raw'] as const)('shows captured OOR edges and CTR action on the %s path, then recovers', (path) => {
    radio.current = structuredClone(IC7300_STATE);
    expect(setCapabilities(structuredClone(IC7300_CAPABILITIES))).toBe(true);
    // Recorded IC-705 out-of-range bytes (tests/fixtures/ic705/scope_out_of_range.json):
    // FIX mode, receiver MAIN, 144.000–144.500 MHz, flags bit 0 set, no pixels.
    const mounted = path === 'managed' ? managed(passband()) : { target: mountPanel(), props: null };
    if (path === 'raw') { emitFrame(); flushSync(); }
    emitFrame({ mode: 1, startFreq: 144_000_000, endFreq: 144_500_000,
      outOfRange: true, pixels: new Uint8Array(0) });
    flushSync();
    const overlay = mounted.target.querySelector('[data-testid="scope-out-of-range"]');
    expect(overlay).not.toBeNull();
    expect(overlay!.textContent).toContain('Frequency outside the fixed scope edges');
    expect(overlay!.textContent).toContain('144.000–144.500 MHz');
    expect(mounted.target.textContent).not.toContain('Scope disconnected');
    overlay!.querySelector<HTMLButtonElement>('button')!.click(); flushSync();
    expect(scopeCommandHarness.dispatch).toHaveBeenCalledExactlyOnceWith({
      name: 'set_scope_mode', params: { mode: 0 },
    });
    if (mounted.props) { resumeFrames(); }
    else emitFrame();
    expect(mounted.target.querySelector('[data-testid="scope-out-of-range"]')).toBeNull();
  });
  it.each([null, 'current'] as const)('never acquires a raw hardware lease for managed %s', (kind) => {
    // True CENTER (mode 0): the null case pins the stationary reference,
    // which SCROLL-C (the fixture default) no longer shows.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) });
    const { target } = managed(kind === null ? null : projection());
    expect(sharedLeaseAcquisitions).toHaveBeenCalledTimes(1);
    expect(streamSubscriptions.hardware).toHaveBeenCalledTimes(1);
    expect(harnessChannels.scope.connect).toHaveBeenCalledTimes(1);
    expect(mockRuntime.acquireHardwareScope).not.toHaveBeenCalled();
    if (kind === null) {
      silenceFrames();
      cleared(target);
      // MOR-2464: with frequency evidence the static CENTER reference
      // stays visible in BOTH areas through the frame-silence gap.
      expectCenterReference(target, true);
    } else expect(target.querySelector('.passband-overlay')).not.toBeNull();
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
  });
  it('preserves waterfall history across a transient frame silence', () => {
    const destroy = vi.spyOn(WaterfallRenderer.prototype, 'destroy');
    const { target } = managed(projection());
    const before = destroy.mock.calls.length;
    silenceFrames();
    expect(target.querySelector('.passband-overlay')).toBeNull();
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
    resumeFrames();
    expect(destroy.mock.calls.length).toBe(before);
    expect(target.querySelector('.waterfall-content canvas')).not.toBeNull();
    destroy.mockRestore();
  });
  it('keeps a recording through frame silence but ends it on selection change without a frame', () => {
    vi.stubEnv('VITE_SCOPE_TRACE_CANDIDATE', '1');
    const { target } = managed(projection());
    target.querySelector<HTMLButtonElement>('[aria-label="Scope render trace"] button')!.click();
    flushSync();
    silenceFrames();
    expect(target.querySelector('[aria-label="Scope render trace"]')?.textContent).toContain('recording');
    runtimeHarness.state.currentCaps = Object.freeze({ scopeSource: 'audio_fft' });
    refreshSpectrumAuthority();
    flushSync();
    expect(target.querySelector('[aria-label="Scope render trace"]')?.textContent).toContain('stopped (source_changed)');
  });
  it('discards waterfall history when provider generation changes', () => {
    const generations = new SvelteMap([['current', 17]]);
    const original = Object.getOwnPropertyDescriptor(runtimeHarness.state, 'currentState')!;
    Object.defineProperty(runtimeHarness.state, 'currentState', {
      configurable: true, get: () => ({ providerGeneration: generations.get('current') }),
    });
    try {
      const { target } = managed(projection());
      const first = target.querySelector('.waterfall-content canvas');
      silenceFrames();
      generations.set('current', 18); flushSync();
      resumeFrames();
      expect(target.querySelector('.waterfall-content canvas')).not.toBe(first);
    } finally {
      Object.defineProperty(runtimeHarness.state, 'currentState', original);
    }
  });
  it('keeps unmanaged mounts on their own hardware lease', () => {
    mountPanel(); mountPanel({ scopeRegion: undefined });
    expect(mockRuntime.acquireHardwareScope).toHaveBeenCalledTimes(2);
    expect(harnessChannels.scope?.connect).toHaveBeenCalledTimes(1);
    expect(streamSubscriptions.hardware).toHaveBeenCalledTimes(2);
  });
  it('retires the old sink and lease when unmanaged ownership transfers to a managed gap', async () => {
    const region = new SvelteMap<string, unknown>([['value', undefined]]);
    const target = mountPanel({ get scopeRegion() { return region.get('value'); } });
    emitFrame({ pixels: new Uint8Array([0, 128, 255]) });
    await flushWaterfallPaint();
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    const oldSink = capturedStreamSinks[0];
    const stream = scopeControllerHarness.stream('hardware');
    const oldFrame = stream.latest(stream.selectedSlot!)!;
    const oldSlot = stream.selectedSlot!;
    const ownLease = mockRuntime.acquireHardwareScope.mock.results[0].value;
    harnessLeases.push(sharedLeaseAcquisitions());
    stream.reset();
    region.set('value', { passband: { state: 'unknown', reason: 'not-observed' }, demanded: true, setDemand: () => {} });
    flushSync();
    expect(streamUnsubscriptions.hardware).toHaveBeenCalledTimes(1);
    expect(mockRuntime.releaseHardwareScope).toHaveBeenCalledExactlyOnceWith(ownLease);
    cleared(target);
    const renderCount = spectrumRendererHarness.render.mock.calls.length;
    oldSink(oldFrame, oldSlot); flushSync(); await flushWaterfallPaint();
    cleared(target);
    expect(spectrumRendererHarness.render).toHaveBeenCalledTimes(renderCount);
    // MOR-4271 review: the stream-effect cleanup CANCELS the panorama
    // scheduler (dispose would kill it permanently) — after this
    // unmanaged→managed transition the next CENTER retarget must still
    // receive animation ticks and reach its target. Re-arm the managed
    // region, deliver a frame whose center moved, then retarget the managed
    // tuple's center: the visual center glides to the new confirmed center.
    region.set('value', {
      passband: Object.freeze({ state: 'current', tuple: Object.freeze({
        frequencyHz: 14_050_000, mode: 'USB', widthHz: 2_400, shiftHz: 0, shift: { kind: 'none' as const }, frameMode: 0,
        startHz: 14_000_000, endHz: 14_100_000 }) }),
      demanded: true, setDemand: () => {},
    });
    // MOR-4451: the retarget follows the confirmed frequency — the harness
    // keeps authority and tuple coherent at each stage.
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    refreshSpectrumAuthority();
    emitFrame({ startFreq: 14_010_000, endFreq: 14_110_000 });
    flushSync();
    region.set('value', {
      passband: Object.freeze({ state: 'current', tuple: Object.freeze({
        frequencyHz: 14_090_000, mode: 'USB', widthHz: 2_400, shiftHz: 0, shift: { kind: 'none' as const }, frameMode: 0,
        startHz: 14_010_000, endHz: 14_110_000 }) }),
      demanded: true, setDemand: () => {},
    });
    authorityHarness.state.current = authority({ frequencyHz: 14_090_000 });
    refreshSpectrumAuthority();
    flushSync();
    const shifts = () => spectrumRendererHarness.render.mock.calls.map((call) => call[4]?.panoramaShiftHz ?? 0);
    await vi.waitFor(() => expect(shifts().at(-1)).toBe(14_090_000 - 14_060_000));
  });
  it.each(['null', 'off'] as const)('clears pixels, coordinates and active captures on %s while shared health stays true', async (boundary) => {
    // True CENTER (mode 0): the null case pins the stationary reference,
    // which SCROLL-C (the fixture default) no longer shows.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) });
    const { target, props, onScopeDemandChange } = managed(projection());
    const shared = harnessLeases.at(-1)!;
    expect(sharedLeaseAcquisitions).toHaveBeenCalledTimes(1);
    expect(mockRuntime.acquireHardwareScope).not.toHaveBeenCalled();
    emitFrame({ pixels: new Uint8Array([0, 128, 255]) });
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect([...spectrumRendererHarness.render.mock.calls.at(-1)![1]]).toEqual([0, 128, 255]);
    const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector('.passband-resize-zone')!;
    pointer(zone, 'pointerdown', 80, 100); pointer(waterfall, 'pointermove', 80, 130);
    const oldCanvas = target.querySelector('canvas');
    if (boundary === 'null') silenceFrames();
    else target.querySelector<HTMLButtonElement>('.scope-demand-toggle')!.click();
    flushSync(); cleared(target);
    // MOR-2464: a projection gap keeps the static CENTER reference in both
    // areas; the viewer-OFF boundary keeps hiding it.
    if (boundary === 'off') expectCenterReference(target, false);
    else expectCenterReference(target, true);
    expect(oldCanvas?.isConnected).toBe(false);
    expect(runtimeHarness.state.mockScopeConnected).toBe(true);
    expect(mockRuntime.acquireHardwareScope).not.toHaveBeenCalled();
    expect(mockRuntime.releaseHardwareScope).not.toHaveBeenCalled();
    pointer(window, 'pointerup', 80, 130);
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 81, 100); pointer(spectrum, 'pointermove', 81, 130); pointer(spectrum, 'pointerup', 81, 130);
    expect(wheelAt(spectrum, 0, { deltaY: 100 })).toBe(true);
    if (boundary === 'null') { silenceFrames(); } else { flushSync(); }
    cleared(target);
    if (boundary === 'off') expectCenterReference(target, false);
    else expectCenterReference(target, true);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
    if (boundary === 'off') {
      expect(onScopeDemandChange).toHaveBeenCalledWith(false);
      silenceFrames();
      target.querySelector<HTMLButtonElement>('.scope-demand-toggle')!.click(); flushSync();
      expect(onScopeDemandChange).toHaveBeenLastCalledWith(true); cleared(target);
      // Demand back ON while frames are still silent: reference returns.
      expectCenterReference(target, true);
    }
    props.set('projection', projection()); resumeFrames();
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    expect(wheelAt(spectrum, 250, { deltaY: 100 })).toBe(true);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_049_000, 0, 'step');
    mockRuntime.releaseHardwareScope(shared);
  });
  it.each(['unknown', 'unsupported'] as const)('keeps the managed sample plane without raw RF fallback for %s passband', (state) => {
    // True CENTER (mode 0): the stationary reference needs scope mode 0,
    // not the SCROLL-C fixture default.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) });
    const { target } = managed(projection(state));
    expect(target.querySelector('canvas')).not.toBeNull();
    expect(target.querySelector('.freq-axis')).not.toBeNull();
    // MOR-2464: the static CENTER carrier reference is not passband
    // geometry — in BOTH areas it shows from frequency evidence while the
    // tuple lags; the filter shade itself stays absent (its geometry is
    // intentionally unavailable until the tuple recovers).
    expectCenterReference(target, true);
    expect(target.querySelector('.passband-overlay')).toBeNull();
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
  });
  it('keeps the static CENTER reference through a focus-like projection gap and restores passband on recovery', () => {
    // True CENTER (mode 0): the stationary reference is CENTER-only since
    // SCROLL-C keeps a fixed window with a moving marker.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) });
    const { target, props } = managed(projection());
    expect(target.querySelectorAll('.tune-line')).toHaveLength(1);
    expect(target.querySelector('.spectrum-area .tune-line')).toBeNull();
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    // Focus pause: frames go silent; only the static reference survives in
    // both areas — no passband geometry is invented from it.
    silenceFrames();
    expectCenterReference(target, true);
    expect(target.querySelector('.passband-overlay')).toBeNull();
    props.set('projection', projection()); resumeFrames();
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    expect(target.querySelectorAll('.tune-line')).toHaveLength(1);
  });
  it('does not infer CENTER proof from a v2 span while the current scope mode is unknown', () => {
    const controls = testScopeControls(0);
    const unknownMode: ScopeControlsViewModel = {
      ...controls, mode: { ...controls.mode, reading: { status: 'unknown' } },
    };
    runtimeHarness.state.currentState = Object.freeze({ providerGeneration: 18, active: 'MAIN' });
    authorityHarness.state.current = authority({ providerGeneration: 18, scopeControls: unknownMode });
    refreshSpectrumAuthority();
    const target = mountPanel();
    expectCenterReference(target, false);
    harnessChannels.scope.fire(new Uint8Array(scopeWire({ sourceId: 'radio',
      viewStartHz: 14_000_000, viewEndHz: 14_100_000 })));
    flushSync();
    silenceFrames();
    expectCenterReference(target, false);
    authorityHarness.state.current = authority({ providerGeneration: 18, scopeControls: controls });
    refreshSpectrumAuthority(); flushSync();
    expectCenterReference(target, true);
  });
  it('pins no false CENTER marker when a FIX projection drops to null', () => {
    authorityHarness.state.current = authority({
      scopeControls: testScopeControls(1),
    });
    refreshSpectrumAuthority();
    const { target, props } = managed(projection('current', 1));
    // FIX with live frame+tuple: proportional waterfall line, canvas
    // marker, no spectrum-area DOM stand-in.
    expect(target.querySelector<HTMLElement>('.waterfall-content .tune-line')).not.toBeNull();
    expect(target.querySelector('.spectrum-area .tune-line')).toBeNull();
    // The post-clear frameScopeMode default (0) is NOT proof of CENTER —
    // the authority's observed FIX scope-control mode must keep the
    // reference hidden in both areas.
    silenceFrames();
    expectCenterReference(target, false);
  });
  it('keeps the static CENTER reference through a strict authority freshness gap in the same session', () => {
    // True CENTER (mode 0) throughout: the stationary reference is
    // CENTER-only since SCROLL-C keeps a fixed window with a moving marker.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) });
    const { target, props } = managed(projection());
    expect(target.querySelector('.spectrum-area .tune-line')).toBeNull();
    expect(target.querySelector('.waterfall-content .tune-line')).not.toBeNull();
    // Focus gap: frames go silent AND the strict authority nulls
    // while provider/session/receiver identity is unchanged. The static
    // ruler must not require a strictly fresh frequency to stay drawn.
    silenceFrames();
    authorityHarness.state.current = null; refreshSpectrumAuthority(); flushSync();
    expectCenterReference(target, true);
    // Refocus: frames and authority return; the normal path resumes.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) }); refreshSpectrumAuthority(); flushSync();
    props.set('projection', projection()); resumeFrames();
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    expect(target.querySelectorAll('.tune-line')).toHaveLength(1);
  });
  it('clears the remembered mode on a provider identity change', () => {
    // True CENTER (mode 0): the remembered reference needs a center mode.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) });
    const { target, props } = managed(projection());
    silenceFrames();
    authorityHarness.state.current = null;
    runtimeHarness.state.currentState = Object.freeze({ source: 'test-state', providerGeneration: 18, active: 'MAIN' });
    refreshSpectrumAuthority(); flushSync();
    expectCenterReference(target, false);
    // The memory is invalidated by the MISMATCH, not consumed by the gap:
    // identity back — the reference returns.
    runtimeHarness.state.currentState = Object.freeze({ source: 'test-state', providerGeneration: 17, active: 'MAIN' });
    refreshSpectrumAuthority(); flushSync();
    expectCenterReference(target, true);
  });
  it('keeps a proven FIX mode hidden through the same freshness gap', () => {
    authorityHarness.state.current = authority({
      scopeControls: testScopeControls(1),
    });
    refreshSpectrumAuthority();
    const { target, props } = managed(projection('current', 1));
    expect(target.querySelector<HTMLElement>('.waterfall-content .tune-line')).not.toBeNull();
    silenceFrames();
    authorityHarness.state.current = null; refreshSpectrumAuthority(); flushSync();
    expectCenterReference(target, false);
  });
  it('retains whole stale geometry with no cue while strict fresh frequency still pans', () => {
    // True CENTER (mode 0) throughout: CENTER-anchored geometry, and the
    // SCROLL-C default would re-anchor proportionally instead.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(0) });
    const { target, props } = managed(projection()); const original = target.querySelector('.passband-overlay')!.getAttribute('style');
    authorityHarness.state.current = authority({ filterWidthHz: null, ifShiftHz: null, scopeControls: testScopeControls(0) }); refreshSpectrumAuthority();
    props.set('projection', projection('stale')); flushSync();
    expect(target.querySelector('.passband-overlay')!.getAttribute('style')).toBe(original);
    // MOR-2425/R41: the geometry is retained with NO cue at all.
    expect(target.querySelector('.passband-freshness')).toBeNull();
    expect(target.textContent).not.toContain('◷');
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
    const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 82, 100); pointer(spectrum, 'pointermove', 82, 120); pointer(spectrum, 'pointerup', 82, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_040_000, 0);
    authorityHarness.state.current = authority({ frequencyHz: null, scopeControls: testScopeControls(0) }); refreshSpectrumAuthority(); flushSync();
    pointer(spectrum, 'pointerdown', 83, 100); pointer(spectrum, 'pointermove', 83, 120); pointer(spectrum, 'pointerup', 83, 120);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
    props.set('projection', projection()); flushSync();
    expect(target.querySelector('.passband-freshness')).toBeNull();
  });
  it('does not grant stale resize even if a separate strict snapshot is current', () => {
    const { target, props } = managed(projection()); const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector('.passband-resize-zone')!;
    pointer(zone, 'pointerdown', 84, 100); pointer(waterfall, 'pointermove', 84, 130);
    props.set('projection', projection('stale')); flushSync();
    pointer(window, 'pointerup', 84, 130);
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
  });
  it('anchors translated stale CENTER geometry at 50% and pans the panorama under it (MOR-2464)', async () => {
    const { target, props } = managed(projection()); const { waterfall } = prepareGeometry(target);
    pointer(waterfall.querySelector('.passband-resize-zone')!, 'pointerdown', 89, 100);
    pointer(waterfall, 'pointermove', 89, 130);
    const initial = projection('stale');
    if (initial.state !== 'stale') throw new Error('stale fixture required');
    const translated = { ...initial, translated: true as const,
      tuple: { ...initial.tuple, frequencyHz: 14_051_000 } };
    props.set('projection', translated);
    // MOR-4451: the translated lead is the radio observed ahead — authority
    // and tuple agree, only the frame lags. The scope-controls mode stays
    // CTR (0, like the delivered CENTER frames) so the harness stream keeps
    // the frame mode instead of republishing the fixture default.
    authorityHarness.state.current = authority({ frequencyHz: 14_051_000, scopeControls: testScopeControls(0) });
    refreshSpectrumAuthority(); flushSync();
    expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    expect(target.querySelector<HTMLElement>('.passband-overlay')!.style.left).toBe('38%');
    expect(target.querySelector<HTMLElement>('.passband-overlay')!.style.width).toBe('24%');
    await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions).toMatchObject({
      tuneHz: 14_051_000, scopeMode: 0,
    }));
    await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions.panoramaShiftHz).toBe(1_000));
    pointer(window, 'pointerup', 89, 130);
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
    emitFrame({ startFreq: 14_001_000, endFreq: 14_101_000, sequence: 2, pixels: new Uint8Array([0, 128, 255]) });
    props.set('projection', { ...translated,
      tuple: { ...translated.tuple, startHz: 14_001_000, endHz: 14_101_000 } });
    flushSync();
    expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
    // The recentered frame must not reset the animation: the offset settles
    // back to zero on its own, never shifting stationary content twice.
    await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions.panoramaShiftHz).toBe(0));
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
  });
  it('keeps projector-produced overlays through a stale frequency gap and staggered recovery while tuning', () => {
    authorityHarness.state.useProductionSelector = true;
    // MOR-4213: the test edits `draft`; every present() delivers it as a NEW
    // snapshot (a JSON round trip, as a `full` envelope arrives), so no snapshot
    // the projector or the view model already saw is ever edited in place.
    // The two independent frequency observations require absolute slot readback.
    const draft = structuredClone(IC7300_STATE);
    const caps: Capabilities = { ...IC7300_STEPPED_CAPABILITIES, vfoReadback: 'absolute' };
    const rx = draft.main!;
    Object.assign(rx, { freqHz: 14_074_000, mode: 'USB', filter: 1, activeSlot: 'A',
      filterWidth: 2400, pbtInner: 128, pbtOuter: 128, dataMode: 0,
      vfoA: { freqHz: 14_074_000, mode: 'USB', filterNum: 1, dataMode: 0 } });
    const paths = ['main', ...Object.keys(rx).map((leaf) => `main.${leaf}`),
      ...Object.keys(rx.vfoA!).map((leaf) => `main.vfoA.${leaf}`)];
    draft.fieldStatus = Object.fromEntries(paths.map((path) => [path, { storePath: path,
      observed: true, freshness: 'fresh', availability: 'available', lastObservedMonotonic: 10 }]));
    function deliver(): ServerState {
      const snapshot = JSON.parse(JSON.stringify(draft)) as ServerState;
      runtimeHarness.state.currentState = snapshot;
      return snapshot;
    }
    let state = deliver(); runtimeHarness.state.currentCaps = caps;
    const input: ScopePassbandDisplayInput = { state, caps, selection: { receiver: 'MAIN', slot: 'A' },
      session: { state: 'connected', epoch: 1 }, frame: null };
    let result = EMPTY_SCOPE_PASSBAND_DISPLAY; let sequence = 0;
    const { target, props } = managed(null);
    const hardwareStream = scopeControllerHarness.stream('hardware');
    let streamGeometry: import('$lib/runtime/scope-frame').ScopeGeometry | null = null;
    hardwareStream.geometry.subscribe((geometry) => { streamGeometry = geometry; });
    function present(_now: number, center: number): void {
      emitFrame({ startFreq: center - 50_000, endFreq: center + 50_000,
        pixels: new Uint8Array([10, 100, 200]), sequence: ++sequence });
      state = deliver(); input.state = state;
      input.frame = { source: 'hardware', receiver: 0, providerGeneration: 1,
        demanded: true, transport: 'connected', transportEpoch: hardwareStream.sessionEpoch, geometry: streamGeometry, lastFrameHasPixels: streamGeometry?.hasPixels === true, receipt: hardwareStream.receipt };
      result = projectScopePassbandDisplay(result, input);
      props.set('projection', result.display); flushSync();
    }
    present(0, 14_074_000); expect(result.display.state).toBe('current');
    rx.vfoA!.freqHz = 14_075_000; draft.fieldStatus['main.vfoA.freqHz'].lastObservedMonotonic = 11;
    present(100, 14_074_000);
    expect(result.display.state).toBe('stale');
    expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    rx.freqHz = 14_075_000; draft.fieldStatus['main.freqHz'].lastObservedMonotonic = 11.1;
    for (let now = 200; now <= 5000; now += 100) {
      present(now, 14_075_000);
      expect(result.display.state).toBe('stale');
      expect(target.querySelectorAll('.tune-line')).toHaveLength(1);
      expect(target.querySelectorAll('.passband-overlay')).toHaveLength(1);
      expect(target.querySelector('.passband-resize-zone')).toBeNull();
    }
    for (const [index, leaf] of ['filterWidth', 'pbtInner', 'pbtOuter'].entries()) {
      draft.fieldStatus[`main.${leaf}`].lastObservedMonotonic = 15.1 + index / 10;
      present(5100 + index * 100, 14_075_000);
      expect(result.display.state).toBe(index === 2 ? 'current' : 'stale');
      expect(target.querySelector('.passband-overlay')).not.toBeNull();
    }

    for (const path of ['main.freqHz', 'main.vfoA.freqHz', 'main.mode', 'main.vfoA.mode']) {
      Object.assign(draft.fieldStatus[path], { freshness: 'stale', availability: 'stale' });
    }
    for (let step = 0; step < 10; step += 1) {
      const frequency = step % 2 === 0 ? 14_076_000 : 14_075_000;
      rx.freqHz = frequency; rx.vfoA!.freqHz = frequency;
      draft.fieldStatus['main.freqHz'].lastObservedMonotonic = 20 + step;
      draft.fieldStatus['main.vfoA.freqHz'].lastObservedMonotonic = 20 + step;
      if (step === 3) draft.fieldStatus['main.filterWidth'].lastObservedMonotonic = 24;
      if (step === 7) draft.fieldStatus['main.pbtInner'].lastObservedMonotonic = 28;
      present(6000 + step * 250, frequency);
      expect(result.display).toMatchObject({ state: 'stale', translated: true,
        tuple: { frequencyHz: 14_075_000 } });
      expect(target.querySelectorAll('.tune-line')).toHaveLength(1);
      expect(target.querySelectorAll('.passband-overlay')).toHaveLength(1);
      expect(target.querySelector('.passband-resize-zone')).toBeNull();
    }

    for (const path of ['main.freqHz', 'main.vfoA.freqHz', 'main.mode', 'main.vfoA.mode']) {
      Object.assign(draft.fieldStatus[path], { freshness: 'fresh', availability: 'available',
        lastObservedMonotonic: 40 });
    }
    for (let step = 0; step < 8; step += 1) {
      const frequency = step % 2 === 0 ? 14_076_000 : 14_075_000;
      rx.freqHz = frequency; rx.vfoA!.freqHz = frequency;
      draft.fieldStatus['main.freqHz'].lastObservedMonotonic = 41 + step;
      draft.fieldStatus['main.vfoA.freqHz'].lastObservedMonotonic = 41 + step;
      if (step === 7) draft.fieldStatus['main.pbtOuter'].lastObservedMonotonic = 48;
      present(9000 + step * 250, frequency);
      expect(result.display.state).toBe(step === 7 ? 'current' : 'stale');
      expect(target.querySelectorAll('.tune-line')).toHaveLength(1);
      expect(target.querySelectorAll('.passband-overlay')).toHaveLength(1);
      if (step < 7) expect(target.querySelector('.passband-resize-zone')).toBeNull();
    }
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
  });
  it('recovers selected-slot geometry through canonical alias hydration without a second width reading', () => {
    authorityHarness.state.useProductionSelector = true;
    // MOR-4213: the test edits `draft`; every present() delivers it as a NEW
    // snapshot (a JSON round trip, as a `full` envelope arrives), so no snapshot
    // the projector or the view model already saw is ever edited in place.
    // Only an absolute provider can bind the receiver aliases to A and then B.
    const draft = structuredClone(IC7300_STATE);
    const caps: Capabilities = { ...IC7300_STEPPED_CAPABILITIES, vfoReadback: 'absolute' };
    const rx = draft.main!;
    Object.assign(rx, { freqHz: 14_074_000, mode: 'USB', filter: 1, activeSlot: 'A',
      filterWidth: 2400, pbtInner: 128, pbtOuter: 128, dataMode: 0,
      vfoA: { freqHz: 14_074_000, mode: 'USB', filterNum: 1, dataMode: 0 },
      vfoB: { freqHz: 14_090_000, mode: 'LSB', filterNum: 2, dataMode: 1 } });
    const paths = ['main', ...Object.keys(rx).map((leaf) => `main.${leaf}`),
      ...['vfoA', 'vfoB'].flatMap(slot => Object.keys(rx.vfoA!).map(leaf => `main.${slot}.${leaf}`))];
    draft.fieldStatus = Object.fromEntries(paths.map(path => [path, { storePath: path,
      observed: true, freshness: 'fresh', availability: 'available', lastObservedMonotonic: 10 }]));
    function deliver(): ServerState {
      const snapshot = JSON.parse(JSON.stringify(draft)) as ServerState;
      runtimeHarness.state.currentState = snapshot;
      return snapshot;
    }
    let state = deliver(); runtimeHarness.state.currentCaps = caps;
    const input: ScopePassbandDisplayInput = { state, caps, selection: null,
      session: { state: 'connected', epoch: 1 }, frame: null };
    const { target, props } = managed(null); let result = EMPTY_SCOPE_PASSBAND_DISPLAY; let sequence = 0;
    const hardwareStream = scopeControllerHarness.stream('hardware');
    let streamGeometry: import('$lib/runtime/scope-frame').ScopeGeometry | null = null;
    hardwareStream.geometry.subscribe((geometry) => { streamGeometry = geometry; });
    function present(center: number): void {
      state = deliver(); input.state = state;
      const active = toRadioViewModel(state, caps)!.vfos.filter(vfo => vfo.isActive);
      const vfo = active.length === 1 ? active[0] : null;
      input.selection = vfo?.slot.kind === 'slotted' ? { receiver: vfo.receiver, slot: vfo.slot.id } : null;
      emitFrame({ startFreq: center - 50_000, endFreq: center + 50_000,
        pixels: new Uint8Array([10, 100, 200]), sequence: ++sequence });
      input.frame = { source: 'hardware', receiver: 0, providerGeneration: 1,
        demanded: true, transport: 'connected', transportEpoch: hardwareStream.sessionEpoch, geometry: streamGeometry, lastFrameHasPixels: streamGeometry?.hasPixels === true, receipt: hardwareStream.receipt };
      result = projectScopePassbandDisplay(result, input);
      props.set('projection', result.display); flushSync();
    }
    present(14_074_000); expect(result.display.state).toBe('current');
    rx.activeSlot = 'B'; draft.fieldStatus['main.activeSlot'].lastObservedMonotonic = 20;
    for (const leaf of Object.keys(rx.vfoB!)) draft.fieldStatus[`main.vfoB.${leaf}`].observed = false;
    rx.filterWidth = 1800; draft.fieldStatus['main.filterWidth'].lastObservedMonotonic = 20.1;
    present(14_074_000);
    expect(input.selection).toEqual({ receiver: 'MAIN', slot: 'B' });
    expect(result.display.state).toBe('unknown');
    expect(target.querySelector('.passband-overlay')).toBeNull();
    expect(target.querySelector('.passband-resize-zone')).toBeNull();
    Object.assign(rx, { freqHz: 14_090_000, mode: 'LSB', filter: 2, dataMode: 1 });
    for (const path of [...Object.keys(rx.vfoB!).map(leaf => `main.vfoB.${leaf}`),
      'main.freqHz', 'main.mode', 'main.filter', 'main.dataMode']) {
      Object.assign(draft.fieldStatus[path], { observed: true, lastObservedMonotonic: 20.2 });
    }
    present(14_090_000); expect(result.display.state).toBe('unknown');
    for (const [index, leaf] of ['pbtInner', 'pbtOuter'].entries()) {
      draft.fieldStatus[`main.${leaf}`].lastObservedMonotonic = 20.3 + index / 10;
      present(14_090_000);
      if (index === 0) expect(target.querySelector('.passband-overlay')).toBeNull();
    }
    expect(result.display).toMatchObject({ state: 'current', tuple: { frequencyHz: 14_090_000, mode: 'LSB', widthHz: 1800 } });
    expect(target.querySelectorAll('.passband-overlay')).toHaveLength(1);
    expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    Object.assign(draft.fieldStatus['main.activeSlot'], {
      lastObservedMonotonic: 30, source: { source: 'command_response' },
    });
    present(14_090_000);
    expect(result.display.state).toBe('unknown');
    expect(target.querySelector('.passband-overlay')).toBeNull();
    for (const [index, leaf] of ['filterWidth', 'pbtInner', 'pbtOuter'].entries()) {
      draft.fieldStatus[`main.${leaf}`].lastObservedMonotonic = 30.1 + index / 10;
      present(14_090_000);
    }
    expect(result.display).toMatchObject({ state: 'current', tuple: { frequencyHz: 14_090_000, widthHz: 1800 } });
    expect(target.querySelectorAll('.passband-overlay')).toHaveLength(1);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
  });
  it('pushes normalized managed frames through existing waterfall registrations on mount and recovery', async () => {
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    let clock = 0;
    const nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => clock);
    const pixels = new Uint8Array([0, 128, 255]);
    const sequenced = (sequence: number) => emitFrame({ pixels, sequence });
    try {
      const { target, props } = managed(projection());
      emitFrame({ pixels, sequence: 1 });
      await flushWaterfallPaint();
      expect([...push.mock.calls.at(-1)![0]]).toEqual([0, 128, 255]);
      expect(push).toHaveBeenCalledTimes(1);
      const firstCanvas = target.querySelector('.waterfall-content canvas');
      // Ordinary live-spaced deliveries with distinct sequences establish
      // a paint history before the recovery frame below.
      for (let sequence = 2; sequence <= 6; sequence += 1) {
        clock += 83;
        sequenced(sequence);
        await flushWaterfallPaint();
      }
      expect(push).toHaveBeenCalledTimes(6);
      const afterLoop = 6;
      silenceFrames();
      expect(target.querySelector<HTMLElement>('.waterfall-history')?.style.visibility).toBe('hidden');
      emitFrame({ pixels }); await flushWaterfallPaint(); expect(push).toHaveBeenCalledTimes(afterLoop);
      clock += 83;
      const beforeResume = push.mock.calls.length;
      resumeFramesWith(pixels);
      await flushWaterfallPaint();
      expect(target.querySelector('.waterfall-content canvas')).toBe(firstCanvas);
      expect(target.querySelector<HTMLElement>('.waterfall-history')?.style.visibility).toBe('visible');
      expect([...push.mock.calls.at(-1)![0]]).toEqual([0, 128, 255]);
      expect(push).toHaveBeenCalledTimes(beforeResume + 1);
    } finally {
      nowSpy.mockRestore();
      push.mockRestore();
    }
  });
  it('preserves raw waterfall push delivery in legacy mode', async () => {
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    try {
      mountPanel(); const frame = emitFrame();
      await flushWaterfallPaint();
      // MOR-4383: the raw pixels still flow unfiltered; the delivery now
      // carries the frame identity (wire defaults seq 1, epoch 1).
      expect(push).toHaveBeenCalledWith(frame.pixels, { slot: 'radio:0', seq: 1, epoch: 1, sentAtMs: expect.any(Number) });
    } finally { push.mockRestore(); }
  });
  it('consolidates backlog handling into the rAF pump: a burst before one animation frame paints only the latest delivery (MOR-4206)', async () => {
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    let clock = 0;
    const nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => clock);
    const generations = new SvelteMap([['current', 17]]);
    const original = Object.getOwnPropertyDescriptor(runtimeHarness.state, 'currentState')!;
    Object.defineProperty(runtimeHarness.state, 'currentState', {
      configurable: true, get: () => ({ source: 'test-state', providerGeneration: generations.get('current'), active: 'MAIN' }),
    });
    try {
      mountPanel();
      let id = 0;
      // One delivery per id, NO paint flush in between: every delivery that
      // reaches the registration must replace the pump's pending frame, so
      // the single animation frame that follows paints only the final one.
      const deliver = (): void => {
        clock += 1;
        emitFrame({ pixels: new Uint8Array(475).fill(++id) });
      };
      const painted = () => push.mock.calls.map(([pixels]) => pixels[0]);
      // Fresh registration: the burst is not suppressed at the
      // registration — the pump coalesces it and paints the LATEST frame,
      // not the first (the MOR-3471 spacing gate painted the first).
      for (let index = 0; index < 6; index += 1) deliver();
      await flushWaterfallPaint();
      expect(painted()).toEqual([6]);
      // A live-spaced delivery gets its own animation frame and paints.
      clock += 83; deliver(); await flushWaterfallPaint();
      expect(painted()).toEqual([6, 7]);
      // A post-gap (>3 s) burst: same consolidation — one rAF paints only
      // the final delivered frame; nothing is suppressed at the boundary.
      clock += 2 * 60 * 60 * 1000;
      for (let index = 0; index < 8; index += 1) deliver();
      await flushWaterfallPaint();
      expect(painted()).toEqual([6, 7, 15]);
      // A burst straddling a provider-switch remount hits the remounted
      // canvas's fresh registration, which is likewise unfiltered: one
      // animation frame paints only its latest delivery.
      clock += 2 * 60 * 60 * 1000;
      deliver(); await flushWaterfallPaint();
      generations.set('current', 18); flushSync();
      for (let index = 0; index < 4; index += 1) deliver();
      await flushWaterfallPaint();
      expect(painted()).toEqual([6, 7, 15, 16, 20]);
      // Live-spaced streaming after the burst paints every frame.
      for (let index = 0; index < 3; index += 1) {
        clock += 83; deliver(); await flushWaterfallPaint();
      }
      expect(painted()).toEqual([6, 7, 15, 16, 20, 21, 22, 23]);
    } finally {
      Object.defineProperty(runtimeHarness.state, 'currentState', original);
      nowSpy.mockRestore();
      push.mockRestore();
    }
  });
  it.each(['tap', 'pan'] as const)('cancels an in-flight %s and DX coordinates when managed frames go silent', (gesture) => {
    const { target } = managed(projection()); const { spectrum, waterfall } = prepareGeometry(target);
    const surface = gesture === 'tap' ? waterfall.querySelector('canvas')! : spectrum;
    const spot = { spotter: 'N0CALL', freq: 14_075_410, call: 'K1ABC', comment: 'test', time_utc: '1200', timestamp: 1 };
    runtimeHarness.state.capturedDxMessage?.({ type: 'dx_spot', spot }); flushSync();
    expect(target.querySelector('.dx-badge')).not.toBeNull();
    pointer(surface, 'pointerdown', 86, 100);
    if (gesture === 'pan') pointer(surface, 'pointermove', 86, 120);
    silenceFrames();
    pointer(surface, 'pointerup', 86, 120);
    runtimeHarness.state.capturedDxMessage?.({ type: 'dx_spot', spot }); flushSync();
    expect(target.querySelector('.dx-badge')).toBeNull(); cleared(target);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(gesture === 'pan' ? 1 : 0);
    if (gesture === 'pan') expect(handlerHarness.vfo.onFreqChange.mock.calls[0][2]).toBe('drag');
  });
  it('routes current managed waterfall tap and wheel through canonical handlers', () => {
    const { target } = managed(projection()); const { waterfall } = prepareGeometry(target);
    const canvas = waterfall.querySelector('canvas')!;
    pointer(canvas, 'pointerdown', 87, 100); pointer(canvas, 'pointerup', 87, 100);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_050_000, 0);
    expect(wheelAt(waterfall, 0, { deltaY: 100 })).toBe(true);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenLastCalledWith(14_049_000, 0, 'step');
  });
  it('obeys an external demanded=false even if the supplied projection is still live', () => {
    const { target, props } = managed(projection());
    props.set('demanded', false); flushSync(); cleared(target);
    // Viewer OFF keeps hiding the reference (MOR-2464 ruling).
    expect(target.querySelector('.tune-line')).toBeNull();
    props.set('projection', projection()); flushSync(); cleared(target);
    expect(target.querySelector('.tune-line')).toBeNull();
    expect(mockRuntime.acquireHardwareScope).not.toHaveBeenCalled();
    props.set('demanded', true); flushSync();
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
  });
  it.each(['failed', 'cancelled'] as const)('keeps pending resize temporary and returns to the qualified tuple after %s', (phase) => {
    const input = projection(); const { target } = managed(input); const { waterfall } = prepareGeometry(target);
    const zone = waterfall.querySelector('.passband-resize-zone')!;
    pointer(zone, 'pointerdown', 85, 100); pointer(waterfall, 'pointermove', 85, 130); pointer(waterfall, 'pointerup', 85, 130);
    expect(handlerHarness.filter.onFilterWidthCommit).toHaveBeenCalledWith(2_700, 0, 17);
    setFilterWidthLifecycle(pendingFilterWidthLifecycle(2_700)); flushSync();
    expect(target.querySelector<HTMLElement>('.passband-overlay')!.style.width).toBe('27%');
    setFilterWidthLifecycle({ outcome: { phase } }); flushSync();
    expect(target.querySelector<HTMLElement>('.passband-overlay')!.style.width).toBe('24%');
    expect(input).toEqual(projection());
  });
});

describe('SpectrumPanel colour roles', () => {
  const distinct = {
    trace: '#010101',
    traceFill: { top: '#020202', bottom: '#030303' },
    grid: '#040404',
    axisText: '#050505',
    tuneLine: '#060606',
    passbandFill: '#070707',
    passbandEdge: '#080808',
  };

  it('sends every role to the renderer options', async () => {
    mountPanel({ colorRoles: distinct });
    emitFrame();
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.lastOptions).toMatchObject({
      lineColor: '#010101', fillColor: '#020202', fillColorBottom: '#030303',
      gridColor: '#040404', textColor: '#050505', tuneLineColor: '#060606',
      passbandFillColor: '#070707', passbandEdgeColor: '#080808',
    });
  });

  it('publishes the DOM-overlay roles as custom properties the overlay styles read', () => {
    const target = mountPanel({ colorRoles: distinct });
    emitFrame();
    const panel = target.querySelector<HTMLElement>('.spectrum-panel')!;
    expect(panel.style.getPropertyValue('--scope-tune-line')).toBe('#060606');
    expect(panel.style.getPropertyValue('--scope-passband-fill')).toBe('#070707');
    expect(panel.style.getPropertyValue('--scope-passband-edge')).toBe('#080808');
    expect(target.querySelector('.tune-line')).not.toBeNull();
    expect(target.querySelector('.passband-overlay')).not.toBeNull();
    expect(spectrumPanelSource).toMatch(
      /\.tune-line\s*\{[^}]*background:\s*var\(--scope-tune-line,\s*rgba\(239, 68, 68, 0\.75\)\)/,
    );
    expect(spectrumPanelSource).toMatch(
      /\.passband-overlay\s*\{[^}]*background:\s*var\(--scope-passband-fill,\s*rgba\(59, 130, 246, 0\.15\)\)/,
    );
    expect(spectrumPanelSource).toMatch(
      /\.passband-overlay\s*\{[^}]*border-left:\s*1px dashed var\(--scope-passband-edge,\s*rgba\(59, 130, 246, 0\.4\)\)/,
    );
    expect(spectrumPanelSource).toMatch(
      /\.passband-overlay\s*\{[^}]*border-right:\s*1px dashed var\(--scope-passband-edge,\s*rgba\(59, 130, 246, 0\.4\)\)/,
    );
  });

  it('leaves an omitted prop on the renderer defaults', async () => {
    mountPanel();
    emitFrame();
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.lastOptions).toMatchObject(
      spectrumColorRolesToOptions(defaultSpectrumColorRoles),
    );
  });

  it('keeps both paths on the default when a role is passed as undefined', async () => {
    const target = mountPanel({
      colorRoles: { tuneLine: undefined, traceFill: { top: undefined, bottom: undefined } },
    });
    emitFrame();
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.lastOptions).toMatchObject({
      tuneLineColor: defaultSpectrumColorRoles.tuneLine,
      fillColor: defaultSpectrumColorRoles.traceFill.top,
      fillColorBottom: defaultSpectrumColorRoles.traceFill.bottom,
    });
    const panel = target.querySelector<HTMLElement>('.spectrum-panel')!;
    expect(panel.style.getPropertyValue('--scope-tune-line')).toBe(defaultSpectrumColorRoles.tuneLine);
  });

  it('takes the unlisted roles from the defaults when only one is overridden', async () => {
    mountPanel({ colorRoles: { tuneLine: '#0a0a0a' } });
    emitFrame();
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.lastOptions).toMatchObject({
      ...spectrumColorRolesToOptions(defaultSpectrumColorRoles),
      tuneLineColor: '#0a0a0a',
    });
  });

  function publishedRoles(target: HTMLElement) {
    const panel = target.querySelector<HTMLElement>('.spectrum-panel')!;
    return JSON.parse(panel.dataset.scopeColorRoles!);
  }

  it('publishes on the root the same seven resolved roles it sends to the renderer', async () => {
    const target = mountPanel({ colorRoles: distinct });
    emitFrame();
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    const published = publishedRoles(target);
    expect(published).toEqual(distinct);
    expect(spectrumRendererHarness.lastOptions).toMatchObject(spectrumColorRolesToOptions(published));
  });

  it('publishes the defaults on the root when no roles are passed', () => {
    expect(publishedRoles(mountPanel())).toEqual(defaultSpectrumColorRoles);
  });

  it('publishes the default on the root for an explicit undefined override', () => {
    const target = mountPanel({
      colorRoles: { tuneLine: undefined, traceFill: { top: undefined, bottom: undefined } },
    });
    expect(publishedRoles(target)).toEqual(defaultSpectrumColorRoles);
  });

  it('resolves the roles once per mount for both the root attribute and the renderer options', async () => {
    spectrumRendererHarness.resolveColorRolesCalls = 0;
    const target = mountPanel({ colorRoles: distinct });
    emitFrame();
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(publishedRoles(target)).toEqual(distinct);
    expect(spectrumRendererHarness.resolveColorRolesCalls).toBe(1);
  });
});

describe('hardware scope drop clears the trace (R53)', () => {
  it('stops painting on drop and repaints only from a post-reconnect frame', async () => {
    const target = mountPanel();
    const spectrum = target.querySelector('.spectrum-area')!;
    emitFrame({ pixels: new Uint8Array(475).fill(64) });
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.render.mock.calls.at(-1)![1][0]).toBe(64);
    const renderersBeforeDrop = spectrumRendererHarness.constructed;

    runtimeHarness.state.mockScopeConnected = false;
    flushSync();

    // No paint surface while the scope is down: the pre-drop frame cannot be
    // repainted, and the peak-hold/average state held by the SpectrumRenderer
    // instance is discarded with it.
    expect(spectrum.querySelector('canvas')).toBeNull();
    spectrumRendererHarness.render.mockClear();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(spectrumRendererHarness.render).not.toHaveBeenCalled();

    runtimeHarness.state.mockScopeConnected = true;
    flushSync();
    expect(spectrum.querySelector('canvas')).not.toBeNull();
    expect(spectrumRendererHarness.constructed).toBe(renderersBeforeDrop + 1);

    // Reconnecting alone paints nothing — the panel kept no pixels to repaint.
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(spectrumRendererHarness.render).not.toHaveBeenCalled();

    emitFrame({ pixels: new Uint8Array(475).fill(100) });
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.render.mock.calls.at(-1)![1][0]).toBe(100);
  });
});

describe('silent raw scope refuses click-to-tune', () => {
  it('clears the stale span on frame silence and tunes again after a fresh frame', () => {
    const target = mountPanel();
    emitFrame({ mode: 1, startFreq: 14_000_000, endFreq: 14_100_000 });
    prepareGeometry(target);

    // One in-span DX spot so the post-silence badge assertion can fail:
    // DxOverlay renders only spots inside the frame span.
    runtimeHarness.state.capturedDxMessage?.({
      type: 'dx_spot',
      spot: {
        spotter: 'N0CALL', freq: 14_075_410, call: 'K1ABC', comment: 'test',
        time_utc: '1200', timestamp: 1,
      },
    });
    flushSync();
    expect(target.querySelector('.dx-badge')).not.toBeNull();

    // Frames stop while the transport stays connected.
    runtimeHarness.state.mockScopeFrameLive = false;
    flushSync();

    authorityHarness.state.current = authority({ frequencyHz: 7_050_000 });
    refreshSpectrumAuthority();
    flushSync();

    const { spectrum, waterfall } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 8, 100);
    pointer(spectrum, 'pointermove', 8, 104);
    pointer(spectrum, 'pointerup', 8, 104);
    const canvas = waterfall.querySelector('canvas')!;
    pointer(canvas, 'pointerdown', 4, 150);
    pointer(canvas, 'pointerup', 4, 150);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    expect(mockRuntime.send).not.toHaveBeenCalled();
    expect(target.querySelector('.dx-badge')).toBeNull();

    runtimeHarness.state.mockScopeFrameLive = true;
    flushSync();
    emitFrame({ mode: 1, startFreq: 7_000_000, endFreq: 7_100_000 });
    // A second waterfall tap at the same point would fall inside the
    // recognizer's double-tap window, so the recovery leg clicks the
    // spectrum release path instead — the same x the neighbouring
    // below-threshold release test uses (104/200 of the 100 kHz span).
    const { spectrum: revivedSpectrum } = prepareGeometry(target);
    pointer(revivedSpectrum, 'pointerdown', 9, 100);
    pointer(revivedSpectrum, 'pointermove', 9, 104);
    pointer(revivedSpectrum, 'pointerup', 9, 104);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(7_052_000, 0);
    expect(mockRuntime.send).not.toHaveBeenCalled();
  });
});

// Clicks on the spectrum and the waterfall turn a position on the picture into
// a frequency, so they need fresh pixels. A DX spot carries its own frequency.
describe('MOR-7233 stale-picture click-to-tune guard', () => {
  const spot = {
    spotter: 'N0CALL', freq: 14_075_410, call: 'K1ABC', comment: 'test',
    time_utc: '1200', timestamp: 1,
  };

  function currentFrameSetup(frequencyHz = 14_050_000) {
    authorityHarness.state.current = authority({ frequencyHz });
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel();
    emitFrame();
    return { target, ...prepareGeometry(target) };
  }

  function clickSpectrum(spectrum: HTMLElement, pointerId: number, clientX: number): void {
    pointer(spectrum, 'pointerdown', pointerId, clientX);
    pointer(spectrum, 'pointerup', pointerId, clientX);
  }

  function tapWaterfall(waterfall: HTMLElement, pointerId: number, clientX: number): void {
    const canvas = waterfall.querySelector('canvas')!;
    pointer(canvas, 'pointerdown', pointerId, clientX);
    pointer(canvas, 'pointerup', pointerId, clientX);
  }

  it('sends nothing from a pixel-less frame, spectrum click and waterfall tap', () => {
    const { spectrum, waterfall } = currentFrameSetup();
    emitFrame({ pixels: null, sequence: 2 });
    clickSpectrum(spectrum, 60, 100);
    tapWaterfall(waterfall, 61, 100);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
  });

  it('sends nothing from a stale frame, spectrum click and waterfall tap', () => {
    const { spectrum, waterfall } = currentFrameSetup();
    scopeControllerHarness.stream('hardware').setFreshness('stale');
    flushSync();
    clickSpectrum(spectrum, 62, 100);
    tapWaterfall(waterfall, 63, 100);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
  });

  it('drops a release whose frame went stale after press', () => {
    const { spectrum } = currentFrameSetup();
    pointer(spectrum, 'pointerdown', 64, 100);
    scopeControllerHarness.stream('hardware').setFreshness('stale');
    flushSync();
    pointer(spectrum, 'pointerup', 64, 100);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
  });

  it('blocks clicks on the previous view after a regrant and tunes the first new frame', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel();
    emitFrame();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click();
    flushSync();
    await flushWaterfallPaint();
    // The server grants another view while the old pixels are still shown:
    // the grant carries no pixels and is stale by construction.
    const stream = scopeControllerHarness.stream('hardware');
    const sub = stream.subscription!;
    stream.handleMessage({ type: 'granted', sourceId: sub.sourceId, receiver: sub.receiver,
      view: { startHz: 14_025_000, endHz: 14_075_000 },
      coverage: { startHz: 14_025_000, endHz: 14_075_000 }, width: 475, fps: 20,
      ...(sub.requestSeq === undefined ? {} : { requestSeq: sub.requestSeq, requestState: 'settled' as const }) });
    flushSync();
    const { spectrum } = prepareGeometry(target);
    clickSpectrum(spectrum, 65, 150);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    // The first frame of the new grant restores the current picture.
    emitFrame({ startFreq: 14_025_000, endFreq: 14_075_000, sequence: 2 });
    clickSpectrum(spectrum, 66, 150);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_063_000, 0);
  });

  it('keeps the painted picture current when its own grant arrives late', () => {
    const { spectrum, waterfall } = currentFrameSetup();
    const stream = scopeControllerHarness.stream('hardware');
    const sub = stream.subscription!;
    stream.handleMessage({ type: 'granted', sourceId: sub.sourceId, receiver: sub.receiver,
      view: { startHz: 14_000_000, endHz: 14_100_000 },
      coverage: { startHz: 14_000_000, endHz: 14_100_000 }, width: 475, fps: 20 });
    flushSync();
    clickSpectrum(spectrum, 70, 104);
    tapWaterfall(waterfall, 71, 100);
    expect(handlerHarness.vfo.onFreqChange.mock.calls).toEqual([[14_052_000, 0], [14_050_000, 0]]);
  });

  it('does not count a refused waterfall tap as the first half of a double tap', () => {
    const { waterfall } = currentFrameSetup();
    scopeControllerHarness.stream('hardware').setFreshness('stale');
    flushSync();
    tapWaterfall(waterfall, 72, 100);
    emitFrame({ sequence: 2 });
    tapWaterfall(waterfall, 73, 100);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_050_000, 0);
  });

  it.each(['spectrum', 'waterfall'] as const)('a receiver change during the press cancels the %s click (MOR-7257)', (surface) => {
    const { spectrum, waterfall } = currentFrameSetup();
    const target = surface === 'spectrum' ? spectrum : waterfall.querySelector('canvas')!;
    pointer(target, 'pointerdown', 80, 100);
    authorityHarness.state.current = authority({ receiver: 1, frequencyHz: 14_050_000 });
    flushSync();
    emitFrame({ receiver: 1, sequence: 2 });
    pointer(target, 'pointerup', 80, 100);
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
  });

  it('tunes the current frame exactly once with frequency and receiver', () => {
    const { spectrum, waterfall } = currentFrameSetup();
    clickSpectrum(spectrum, 67, 104);
    tapWaterfall(waterfall, 68, 100);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenNthCalledWith(1, 14_052_000, 0);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenNthCalledWith(2, 14_050_000, 0);
  });

  it('tunes a fresh frame that has pixels and is flagged out of range', () => {
    const { spectrum } = currentFrameSetup();
    emitFrame({ outOfRange: true, sequence: 2 });
    clickSpectrum(spectrum, 69, 104);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_052_000, 0);
  });

  it('still tunes a DX spot while the picture is not current', () => {
    const { target } = currentFrameSetup();
    scopeControllerHarness.stream('hardware').setFreshness('stale');
    flushSync();
    runtimeHarness.state.capturedDxMessage?.({ type: 'dx_spot', spot });
    flushSync();
    target.querySelector<HTMLButtonElement>('.dx-badge')!.click();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_075_000, 0);
  });
});

// MOR-4256 — drag-to-tune live preview. The snapped drag candidate is a
// reactive, display-only preview published at most once per animation
// frame: in CENTER scope it leads the panorama target (spectrum, waterfall,
// band plan and DX overlay retarget under the pointer, redrawing the cached
// last frame — no scope frame arrives); in FIX scope the same preview state
// moves the tune marker and the passband instead. The release still emits
// exactly one snapped VFO intent.
describe('drag-to-tune live preview (MOR-4256)', () => {
  // Deterministic panorama: under prefers-reduced-motion the viewport
  // retarget snaps instead of gliding, so the preview shift is exact on the
  // next painted frame.
  function stubReducedMotion(): () => void {
    const original = window.matchMedia;
    window.matchMedia = vi.fn().mockReturnValue({
      matches: true, addEventListener: () => {}, removeEventListener: () => {},
      addListener: () => {}, removeListener: () => {},
    }) as unknown as typeof window.matchMedia;
    return () => { window.matchMedia = original; };
  }

  // The drag preview commits on a requestAnimationFrame callback (the rAF
  // stub at the top of this file defers it to a macrotask); the canvases
  // then repaint from the new options on their own rAF. Await both turns
  // and re-sync the deriveds in between.
  async function flushPreviewPaint(): Promise<void> {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 0));
  }

  it('retargets the panorama viewport at the snapped candidate on each preview frame without a new scope frame', async () => {
    const restore = stubReducedMotion();
    try {
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
      const target = mountPanel();
      emitFrame();
      const { spectrum } = prepareGeometry(target);
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(0));
      const settledCalls = spectrumRendererHarness.render.mock.calls.length;
      const paintedFrame = spectrumRendererHarness.render.mock.calls.at(-1)![1];

      pointer(spectrum, 'pointerdown', 31, 100);
      pointer(spectrum, 'pointermove', 31, 120);
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(-10_000));
      // viewportStartFreq = centerHz - spanHz / 2 tracks the candidate.
      expect(spectrumRendererHarness.render).toHaveBeenCalledTimes(settledCalls + 1);
      expect(JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view).toEqual({ follow: 'vfo', spanHz: 100_000 });
      expect(spectrumRendererHarness.lastOptions.centerHz).toBe(14_040_000);
      expect(spectrumRendererHarness.lastOptions.centerHz
        - spectrumRendererHarness.lastOptions.spanHz / 2).toBe(13_990_000);

      pointer(spectrum, 'pointermove', 31, 140);
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(-20_000));
      expect(spectrumRendererHarness.render).toHaveBeenCalledTimes(settledCalls + 2);
      expect(JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view).toEqual({ follow: 'vfo', spanHz: 100_000 });

      // Every repaint since the press drew the SAME cached frame pixels —
      // the preview never waits for a new scope frame.
      const previewCalls = spectrumRendererHarness.render.mock.calls.slice(settledCalls);
      expect(previewCalls.length).toBeGreaterThan(0);
      for (const call of previewCalls) expect(call[1]).toBe(paintedFrame);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
      expect(handlerHarness.vfo.onFreqChange.mock.calls.every((call) => call[2] === 'drag')).toBe(true);
      expect(mockRuntime.send).not.toHaveBeenCalled();
      pointer(spectrum, 'pointerup', 31, 140);
    } finally {
      restore();
    }
  });

  it('submits paced absolute targets during moves and an exact snapped target on pointer-up', async () => {
    const restore = stubReducedMotion();
    try {
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
      const target = mountPanel();
      emitFrame();
      const { spectrum } = prepareGeometry(target);
      pointer(spectrum, 'pointerdown', 32, 100);
      pointer(spectrum, 'pointermove', 32, 120);
      await flushPreviewPaint();
      pointer(spectrum, 'pointermove', 32, 130);
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(-15_000));
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
      expect(handlerHarness.vfo.onFreqChange.mock.calls.every((call) => call[2] === 'drag')).toBe(true);
      expect(mockRuntime.send).not.toHaveBeenCalled();
      pointer(spectrum, 'pointerup', 32, 130);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(3);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_035_000, 0);
    } finally {
      restore();
    }
  });

  it.each([14_034_000, 14_060_000])('keeps actual VFO digits on every drag target through coalescing and stale readbacks until fresh %i', async (settledHz) => {
    const restore = stubReducedMotion();
    const adapters = await import('$lib/runtime/adapters/panel-adapters');
    const actualAdapters = await vi.importActual<typeof adapters>('$lib/runtime/adapters/panel-adapters');
    const capabilities = await import('$lib/stores/capabilities.svelte');
    const actualCapabilities = await vi.importActual<typeof capabilities>('$lib/stores/capabilities.svelte');
    const radio = await import('$lib/stores/radio.svelte');
    const commands = await import('$lib/stores/commands.svelte');
    const transport = await import('$lib/transport/ws-client');
    const send = vi.spyOn(transport, 'sendCommand').mockReturnValue(true);
    // The file-wide MOR-4241 dispatch spy stands in for the CTR intent; this
    // test needs the production dispatch so the release reaches the transport.
    const intents = await vi.importActual<typeof import('$lib/runtime/commands/radio-intents')>(
      '$lib/runtime/commands/radio-intents');
    scopeCommandHarness.dispatch.mockImplementation(intents.dispatchRadioIntent);
    const pending = vi.spyOn(adapters, 'getPendingFrequencyHz')
      .mockImplementation(actualAdapters.getPendingFrequencyHz);
    const vfo = vi.spyOn(adapters, 'getVfoHandlers').mockImplementation(actualAdapters.getVfoHandlers);
    const getCapabilities = vi.spyOn(capabilities, 'getCapabilities')
      .mockImplementation(actualCapabilities.getCapabilities);
    vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
    const advancePreview = async () => {
      await vi.advanceTimersByTimeAsync(1);
      flushSync();
      await vi.advanceTimersByTimeAsync(1);
      flushSync();
    };
    try {
      const state: ServerState = structuredClone(IC7300_STATE);
      state.main!.freqHz = 14_050_000;
      state.main!.activeSlot = 'A';
      state.main!.vfoA = { freqHz: 14_050_000, mode: 'USB', filterNum: 1, dataMode: 0 };
      for (const path of ['main.activeSlot', ...Object.keys(state.main!.vfoA).map((leaf) => `main.vfoA.${leaf}`)]) {
        state.fieldStatus![path] = { ...state.fieldStatus!['main.freqHz'], storePath: path, observed: true, freshness: 'fresh', availability: 'available' };
      }
      expect(capabilities.setCapabilities(IC7300_STEPPED_CAPABILITIES)).toBe(true);
      expect(radio.setRadioState(state)).toBe(true);
      runtimeHarness.state.currentState = radio.getRadioState();
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000,
        providerGeneration: state.providerGeneration, scopeControls: testScopeControls(state.scopeControls!.mode!) });
      const target = mountPanel();
      const readout = document.createElement('div'); document.body.append(readout);
      components.push(mount(VfoSurface, { target: readout, props: {
        get viewModel() { return toRadioViewModel(radio.getRadioState(), IC7300_STEPPED_CAPABILITIES)!; },
        onTuneFrequency: noop,
        get pendingFrequencyHz() {
          const hz = actualAdapters.getTuningBurstFrequencyHz(0) ?? actualAdapters.getPendingFrequencyHz(0);
          return hz === null ? {} : { MAIN: hz };
        },
      } }));
      const digits = () => readout.querySelector('[data-vfo-freq]')!.textContent!.replace(/\D/g, '');
      emitFrame({ mode: state.scopeControls!.mode! });
      const { spectrum } = prepareGeometry(target);
      pointer(spectrum, 'pointerdown', 42, 100);
      for (const x of [120, 133]) {
        pointer(spectrum, 'pointermove', 42, x);
        await advancePreview();
        expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz)
          .toBe(x === 120 ? -10_000 : -16_000);
        expect(digits()).toContain(String(x === 120 ? 14_040_000 : 14_034_000));
        expect(actualAdapters.getTuningBurstFrequencyHz(0)).toBe(x === 120 ? 14_040_000 : 14_034_000);
        expect(send).toHaveBeenCalledTimes(1);
      }
      const first = commands.getCommandLifecycles()[0];
      commands.acknowledgeCommand(first.id, first.originalEpoch, first.originalEpoch);
      const ownEcho = structuredClone(state);
      ownEcho.observationSeq = (state.observationSeq ?? 0) + 1;
      ownEcho.main!.freqHz = 14_040_000; ownEcho.main!.vfoA!.freqHz = 14_040_000;
      ownEcho.fieldStatus!['main.freqHz'].lastObservedMonotonic!++;
      expect(radio.setRadioState(ownEcho)).toBe(true);
      runtimeHarness.state.currentState = radio.getRadioState();
      authorityHarness.state.current = authority({ frequencyHz: 14_040_000, providerGeneration: state.providerGeneration, scopeControls: testScopeControls(state.scopeControls!.mode!) });
      refreshSpectrumAuthority();
      emitFrame({ mode: state.scopeControls!.mode!, startFreq: 13_990_000, endFreq: 14_090_000 });
      await advancePreview();
      expect(digits()).toContain('14034000');
      pointer(spectrum, 'pointermove', 42, 133); await advancePreview();
      expect(digits()).toContain('14034000');
      expect(spectrumRendererHarness.lastOptions.centerHz).toBe(14_034_000);
      pointer(spectrum, 'pointerup', 42, 133);
      expect(send).toHaveBeenLastCalledWith('set_freq',
        { freq: 14_034_000, receiver: 0 }, expect.any(String));
      expect(commands.getCommandLifecycles()).toHaveLength(2);
      const final = commands.getCommandLifecycles().at(-1)!;
      commands.acknowledgeCommand(final.id, final.originalEpoch, final.originalEpoch);
      expect(actualAdapters.getPendingFrequencyHz(0)).toBe(14_034_000);
      await vi.advanceTimersByTimeAsync(201);
      flushSync();
      expect(actualAdapters.getTuningBurstFrequencyHz(0)).toBeNull();
      await advancePreview();
      expect(actualAdapters.getPendingFrequencyHz(0)).toBe(14_034_000);
      expect(spectrumRendererHarness.lastOptions.panoramaShiftHz).toBe(-6_000);
      expect(spectrumRendererHarness.lastOptions.centerHz).toBe(14_034_000);
      expect(send).toHaveBeenCalledTimes(2);
      const stale = structuredClone(ownEcho);
      stale.observationSeq!++;
      stale.main!.freqHz = 14_040_000;
      stale.main!.vfoA!.freqHz = 14_040_000;
      stale.fieldStatus!['main.freqHz'] = { ...stale.fieldStatus!['main.freqHz'], lastObservedMonotonic: (ownEcho.fieldStatus!['main.freqHz'].lastObservedMonotonic ?? 0) + 1 };
      expect(radio.setRadioState(stale)).toBe(true);
      runtimeHarness.state.currentState = radio.getRadioState();
      authorityHarness.state.current = authority({ frequencyHz: 14_040_000, providerGeneration: state.providerGeneration, scopeControls: testScopeControls(state.scopeControls!.mode!) });
      refreshSpectrumAuthority(); await advancePreview();
      expect(digits()).toContain('14034000');
      expect(spectrumRendererHarness.lastOptions.centerHz).toBe(14_034_000);
      const confirmed = structuredClone(stale);
      confirmed.observationSeq!++;
      confirmed.main!.freqHz = settledHz; confirmed.main!.vfoA!.freqHz = settledHz;
      confirmed.fieldStatus!['main.freqHz'].lastObservedMonotonic!++;
      expect(radio.setRadioState(confirmed)).toBe(true);
      runtimeHarness.state.currentState = radio.getRadioState();
      authorityHarness.state.current = authority({ frequencyHz: settledHz, providerGeneration: state.providerGeneration, scopeControls: testScopeControls(state.scopeControls!.mode!) });
      refreshSpectrumAuthority(); await advancePreview();
      expect(actualAdapters.getPendingFrequencyHz(0)).toBeNull();
      expect(digits()).toContain(String(settledHz));
      expect(radio.setRadioState(stale)).toBe(false);
      await advancePreview(); expect(digits()).toContain(String(settledHz));
    } finally {
      send.mockRestore();
      scopeCommandHarness.dispatch.mockReset();
      pending.mockRestore();
      vfo.mockRestore();
      getCapabilities.mockRestore();
      commands.resetCommandLifecycle();
      radio.resetRadioState();
      capabilities.clearCapabilities();
      restore();
      vi.useRealTimers();
    }
  });

  it.each(['pointercancel', 'lostpointercapture'] as const)(
    'clears the preview on %s and returns the viewport to the confirmed frequency',
    async (ending) => {
      const restore = stubReducedMotion();
      try {
        authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
        const target = mountPanel();
        emitFrame();
        const { spectrum } = prepareGeometry(target);
        pointer(spectrum, 'pointerdown', 33, 100);
        pointer(spectrum, 'pointermove', 33, 120);
        await flushPreviewPaint();
        await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(-10_000));
        pointer(spectrum, ending, 33, 120);
        await flushPreviewPaint();
        await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(0));
        expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(1);
      expect(handlerHarness.vfo.onFreqChange.mock.calls.every((call) => call[2] === 'drag')).toBe(true);
        expect(mockRuntime.send).not.toHaveBeenCalled();
      } finally {
        restore();
      }
    },
  );

  it('retargets the waterfall viewport through updateOptions when the drag runs on the waterfall surface', async () => {
    const restore = stubReducedMotion();
    try {
      const updateSpy = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
      const target = mountPanel();
      emitFrame();
      const { waterfall } = prepareGeometry(target);
      pointer(waterfall, 'pointerdown', 34, 100);
      pointer(waterfall, 'pointermove', 34, 120);
      await flushPreviewPaint();
      await vi.waitFor(() => {
        const options = updateSpy.mock.calls.at(-1)?.[0];
        expect(options?.centerHz).toBe(14_040_000);
        expect(options?.panoramaShiftHz).toBe(-10_000);
      });
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(1);
      expect(handlerHarness.vfo.onFreqChange.mock.calls.every((call) => call[2] === 'drag')).toBe(true);
      pointer(waterfall, 'pointerup', 34, 120);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_040_000, 0);
    } finally {
      restore();
    }
  });

  // The waterfall canvas's tap recognizer captures the pointer on
  // pointerdown; when the panel drag crosses its threshold the panel
  // re-captures the pointer on `.waterfall-content` and the canvas's
  // lostpointercapture bubbles up. That transfer must NOT cancel the drag.
  it('survives the waterfall canvas capture transfer and still previews and commits once', async () => {
    const restore = stubReducedMotion();
    try {
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
      const target = mountPanel();
      emitFrame();
      const { waterfall } = prepareGeometry(target);
      const canvas = waterfall.querySelector('canvas')!;
      pointer(canvas, 'pointerdown', 37, 100);
      pointer(canvas, 'pointermove', 37, 120);
      // The recognizer's capture on the canvas is released when the panel
      // takes the pointer over; the bubbling event is not a loss.
      pointer(canvas, 'lostpointercapture', 37, 120);
      pointer(canvas, 'pointermove', 37, 130);
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(-15_000));
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
      expect(handlerHarness.vfo.onFreqChange.mock.calls.every((call) => call[2] === 'drag')).toBe(true);
      pointer(canvas, 'pointerup', 37, 130);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(3);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_035_000, 0);
    } finally {
      restore();
    }
  });

  it('retires the preview the moment the captured context changes and rejects the release', async () => {
    const restore = stubReducedMotion();
    try {
      // True CENTER (mode 0): the preview pans the panorama under a
      // stationary center, which SCROLL-C (the fixture default) has no claim to.
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(0) });
      const target = mountPanel();
      emitFrame();
      const { spectrum } = prepareGeometry(target);
      pointer(spectrum, 'pointerdown', 38, 100);
      pointer(spectrum, 'pointermove', 38, 120);
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(-10_000));
      // A retune from another client lands mid-drag: the preview anchored
      // to the captured 14.050 MHz must not retarget the new observation.
      authorityHarness.state.current = authority({ frequencyHz: 7_050_000, scopeControls: testScopeControls(0) });
      refreshSpectrumAuthority();
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.centerHz).toBe(7_050_000));
      // The release-side staleness guard already refuses the commit.
      pointer(spectrum, 'pointerup', 38, 120);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(1);
      expect(handlerHarness.vfo.onFreqChange.mock.calls.every((call) => call[2] === 'drag')).toBe(true);
      expect(mockRuntime.send).not.toHaveBeenCalled();
    } finally {
      restore();
    }
  });

  it('retires the preview when the drag surface geometry changes mid-drag', async () => {
    const restore = stubReducedMotion();
    try {
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
      const target = mountPanel();
      emitFrame();
      const { spectrum } = prepareGeometry(target);
      pointer(spectrum, 'pointerdown', 40, 100);
      pointer(spectrum, 'pointermove', 40, 120);
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(-10_000));
      // A window resize re-lays the surface out mid-drag: the captured
      // Hz-per-pixel mapping is stale, so the preview retires on the next
      // frame instead of projecting with it (the release is rejected by
      // the same geometry check).
      rect(spectrum, 0, 400);
      pointer(spectrum, 'pointermove', 40, 130);
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(0));
      pointer(spectrum, 'pointerup', 40, 130);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(1);
      expect(handlerHarness.vfo.onFreqChange.mock.calls.every((call) => call[2] === 'drag')).toBe(true);
      expect(mockRuntime.send).not.toHaveBeenCalled();
    } finally {
      restore();
    }
  });

  it('shows the FIX-mode preview when the drag pulls the candidate into the window from outside it', async () => {
    const restore = stubReducedMotion();
    try {
      // Confirmed frequency sits OUTSIDE the fixed 14.000-14.100 window:
      // no marker at rest.
      authorityHarness.state.current = authority({ frequencyHz: 14_200_000, scopeControls: testScopeControls(1) });
      const target = mountPanel();
      emitFrame({ mode: 1 });
      const { spectrum } = prepareGeometry(target);
      expect(target.querySelector('.waterfall-content .tune-line')).toBeNull();

      pointer(spectrum, 'pointerdown', 39, 100);
      // dx=300 px at 500 Hz/px pulls the candidate to 14.050 MHz — inside.
      pointer(spectrum, 'pointermove', 39, 400);
      await flushPreviewPaint();
      expect(target.querySelector<HTMLElement>('.waterfall-content .tune-line')!.style.left).toBe('50%');
      expect(target.querySelector<HTMLElement>('.waterfall-content .passband-overlay')!.style.left).toBe('38%');
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.tuneHz).toBe(14_050_000));
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(1);
      expect(handlerHarness.vfo.onFreqChange.mock.calls.every((call) => call[2] === 'drag')).toBe(true);
      pointer(spectrum, 'pointerup', 39, 400);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_050_000, 0);
      // Released: the marker hides again until the radio confirms a
      // frequency inside the window.
      expect(target.querySelector('.waterfall-content .tune-line')).toBeNull();
    } finally {
      restore();
    }
  });

  it('moves the FIX-mode tune marker and passband with the preview and leaves the panorama parked', async () => {
    const restore = stubReducedMotion();
    try {
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000, scopeControls: testScopeControls(1) });
      const target = mountPanel();
      emitFrame({ mode: 1 });
      const { spectrum } = prepareGeometry(target);
      const tuneLine = () => target.querySelector<HTMLElement>('.waterfall-content .tune-line')!;
      const overlay = () => target.querySelector<HTMLElement>('.waterfall-content .passband-overlay')!;
      expect(tuneLine().style.left).toBe('50%');
      expect(overlay().style.left).toBe('38%');

      pointer(spectrum, 'pointerdown', 35, 100);
      pointer(spectrum, 'pointermove', 35, 120);
      await flushPreviewPaint();
      // FIX has no panorama glide: the preview moves the proportional
      // marker (canvas tuneHz + DOM tune-line) and the passband overlay.
      expect(tuneLine().style.left).toBe('40%');
      expect(overlay().style.left).toBe('28%');
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.tuneHz).toBe(14_040_000));
      expect(spectrumRendererHarness.lastOptions.panoramaShiftHz).toBe(0);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(1);
      expect(handlerHarness.vfo.onFreqChange.mock.calls.every((call) => call[2] === 'drag')).toBe(true);

      pointer(spectrum, 'pointerup', 35, 120);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_040_000, 0);
      // The preview dies with the gesture: the marker returns to the
      // confirmed frequency until the radio reports the new one.
      expect(tuneLine().style.left).toBe('50%');
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.tuneHz).toBe(14_050_000));
    } finally {
      restore();
    }
  });

  it('schedules at most one preview update per animation frame and applies the latest candidate', async () => {
    const restore = stubReducedMotion();
    try {
      authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
      const target = mountPanel();
      emitFrame();
      const { spectrum } = prepareGeometry(target);
      pointer(spectrum, 'pointerdown', 36, 100);
      // Settle any paint scheduled by the frame delivery first, so the
      // counted window starts from a clean rAF slate.
      await flushPreviewPaint();
      vi.mocked(requestAnimationFrame).mockClear();
      // A 120 Hz pointermove stream inside ONE animation frame: the View
      // takes every candidate synchronously while the canvas keeps AT MOST
      // one pending redraw request per surface.
      pointer(spectrum, 'pointermove', 36, 110);
      expect(vi.mocked(requestAnimationFrame)).toHaveBeenCalledTimes(2);
      pointer(spectrum, 'pointermove', 36, 120);
      pointer(spectrum, 'pointermove', 36, 130);
      expect(vi.mocked(requestAnimationFrame)).toHaveBeenCalledTimes(2);
      await flushPreviewPaint();
      await vi.waitFor(() => expect(spectrumRendererHarness.lastOptions?.panoramaShiftHz).toBe(-15_000));
      pointer(spectrum, 'pointerup', 36, 130);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(4);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_035_000, 0);
    } finally {
      restore();
    }
  });
});

// MOR-2464 — the center panorama. In CENTER scope the carrier+passband
// indicator is anchored at 50% while the visual viewport glides toward the
// commanded frequency; a late recentered frame never restarts or double-shifts.
describe('center panorama motion (MOR-2464)', () => {
  const PANORAMA_TUPLE = Object.freeze({ frequencyHz: 14_050_000, mode: 'USB',
    widthHz: 2_400, shiftHz: 0, shift: { kind: 'none' as const }, frameMode: 0, startHz: 14_000_000, endHz: 14_100_000 });
  // Frame centered on `centerHz` (±halfSpan); `translatedDeltaHz` builds the
  // translated-stale variant whose frequency leads the frame.
  // MOR-4270: the frame window rides real wire frames (emitFrame) and the
  // region carries the passband tuple; `translatedDeltaHz` keeps building
  // the translated-stale variant.
  function panoramaProjection(centerHz = 14_050_000, halfSpan = 50_000, sequence = 1,
    translatedDeltaHz?: number) {
    const start = centerHz - halfSpan;
    const end = centerHz + halfSpan;
    const tuple = Object.freeze({ ...PANORAMA_TUPLE,
      frequencyHz: 14_050_000 + (translatedDeltaHz ?? centerHz - 14_050_000),
      startHz: translatedDeltaHz === undefined ? start : PANORAMA_TUPLE.startHz,
      endHz: translatedDeltaHz === undefined ? end : PANORAMA_TUPLE.endHz });
    emitFrame({
      startFreq: translatedDeltaHz === undefined ? start : PANORAMA_TUPLE.startHz,
      endFreq: translatedDeltaHz === undefined ? end : PANORAMA_TUPLE.endHz,
      sequence,
    });
    return Object.freeze(translatedDeltaHz === undefined
      ? { state: 'current' as const, tuple }
      : { state: 'stale' as const, translated: true as const, tuple });
  }
  function mountPanorama(initial: ReturnType<typeof panoramaProjection>) {
    const props = new SvelteMap<string, unknown>([['projection', initial], ['demanded', true]]);
    harnessLeases.push(mockRuntime.acquireHardwareScope());
    // MOR-4451: the follow view centres on the radio's confirmed
    // (authority) frequency, so the harness keeps the coherent-radio shape
    // — the authority observes what the tuple proves — and these tests pin
    // glide, pending and burst mechanics rather than an incidental
    // tuple/authority gap. Stages that move the tuple realign the
    // authority alongside (same frequency, same receiver unless stated).
    authorityHarness.state.current = authority({ frequencyHz: initial.tuple.frequencyHz });
    const target = mountPanel({
      get scopeRegion() {
        return Object.freeze({ passband: props.get('projection'),
          demanded: props.get('demanded') as boolean, setDemand: () => {} });
      },
      get scopeDemanded() { return props.get('demanded') as boolean; },
    });
    emitFrame({ startFreq: 14_000_000, endFreq: 14_100_000 });
    return { target, props };
  }
  const recordedShifts = (): number[] =>
    spectrumRendererHarness.render.mock.calls.map((call) => call[4]?.panoramaShiftHz ?? 0);
  // An intermediate shift exists only inside the real 0-100 ms PANORAMA_SETTLE_MS
  // band, and the rAF-as-setTimeout frame that renders it can miss that band on
  // a loaded machine (quick run 36308962513 lost it; the same flake hit
  // `does not bounce ...` in full run 40803166710). Drive the panorama clock from a
  // stubbed performance.now stepped per tick instead, so the asserted state no
  // longer depends on real elapsed time or on how many frames ran. The caller
  // owns `vi.unstubAllGlobals()`.
  const stubPanoramaClock = (): ((ms: number) => Promise<void>) => {
    let panoramaNow = 0;
    vi.stubGlobal('performance', { now: () => panoramaNow });
    return async (ms) => {
      panoramaNow += ms;
      await new Promise((resolve) => setTimeout(resolve, 0));
    };
  };
  const bindingOrders = (
    updateSpy: { mock: { calls: unknown[][]; invocationCallOrder: number[] } },
    center: number, shift: number,
  ) => {
    const orders: number[] = [];
    updateSpy.mock.calls.forEach((call, index) => {
      const opts = call[0] as Partial<WaterfallOptions> | undefined;
      if (opts?.centerHz === center && opts?.panoramaShiftHz === shift) {
        orders.push(updateSpy.mock.invocationCallOrder[index]);
      }
    });
    return orders;
  };
  it('glides the panorama across a translated→recentered transition through real intermediate frames', async () => {
    let panoramaNow = 0;
    vi.stubGlobal('performance', { now: () => panoramaNow });
    try {
      const { target, props } = mountPanorama(panoramaProjection());
      props.set('projection', panoramaProjection(14_050_000, 50_000, 1, 1_000));
      // MOR-4451: the translated lead is the radio observed ahead (authority
      // and tuple agree, as in the held-key shape) — only the frame lags.
      authorityHarness.state.current = authority({ frequencyHz: 14_051_000 });
      refreshSpectrumAuthority(); flushSync();
      panoramaNow = 40;
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
      expect(target.querySelector<HTMLElement>('.passband-overlay')!.style.left).toBe('38%');
      await vi.waitFor(() => expect(recordedShifts().some((v) => v > 0 && v < 1_000)).toBe(true));
      panoramaNow = 140;
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(1_000));
      props.set('projection', panoramaProjection(14_051_000, 50_000, 2)); flushSync();
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(0));
      expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('retargets a rapid reversal without overshoot and keeps the carrier anchored', async () => {
    const { target, props } = mountPanorama(panoramaProjection());
    props.set('projection', panoramaProjection(14_050_000, 50_000, 1, 1_000));
    authorityHarness.state.current = authority({ frequencyHz: 14_051_000 });
    refreshSpectrumAuthority(); flushSync();
    props.set('projection', panoramaProjection(14_050_000, 50_000, 1, -1_000));
    authorityHarness.state.current = authority({ frequencyHz: 14_049_000 });
    refreshSpectrumAuthority(); flushSync();
    await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(-1_000));
    const shifts = recordedShifts();
    expect(Math.max(...shifts.map(Math.abs))).toBeLessThanOrEqual(1_000);
    expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
    expect(mockRuntime.send).not.toHaveBeenCalled();
  });

  it('snaps the panorama under prefers-reduced-motion with no animated frames', async () => {
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockReturnValue({ matches: true, addEventListener: () => {},
      removeEventListener: () => {}, addListener: () => {}, removeListener: () => {},
    }) as unknown as typeof window.matchMedia;
    try {
      const { target, props } = mountPanorama(panoramaProjection());
      spectrumRendererHarness.render.mockClear();
      props.set('projection', panoramaProjection(14_050_000, 50_000, 1, 1_000));
      authorityHarness.state.current = authority({ frequencyHz: 14_051_000 });
      refreshSpectrumAuthority(); flushSync();
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
      await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
      expect(recordedShifts().every((v) => v === 1_000)).toBe(true);
      expect(recordedShifts().length).toBeGreaterThan(0);
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it('maps a settled animated viewport click to its carrier frequency', async () => {
    const { target, props } = mountPanorama(panoramaProjection());
    const { waterfall } = prepareGeometry(target);
    props.set('projection', panoramaProjection(14_050_000, 50_000, 1, 1_000));
    authorityHarness.state.current = authority({ frequencyHz: 14_051_000 });
    refreshSpectrumAuthority(); flushSync();
    await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(1_000));
    const canvas = waterfall.querySelector('canvas')!;
    pointer(canvas, 'pointerdown', 95, 100);
    pointer(canvas, 'pointerup', 95, 100);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_051_000, 0);
  });

  // MOR-2464 owner regression: click-to-tune on the panorama. The upper
  // (spectrum) area has no tap recognizer of its own — unlike WaterfallCanvas
  // — so a press/release below the drag threshold must resolve as a click
  // through the SAME release-driven path (pointerup, never the native click
  // event) and tune to the clicked position through the visual viewport.
  it('tunes a panorama spectrum-area click to the clicked frequency with the native click inert', () => {
    const { target } = mountPanorama(panoramaProjection());
    const { spectrum } = prepareGeometry(target);
    const canvas = spectrum.querySelector('canvas')!;
    pointer(canvas, 'pointerdown', 21, 100);
    pointer(canvas, 'pointerup', 21, 100);
    // The browser follows pointerup with a native click — it must stay
    // inert so one physical click emits exactly one frequency command.
    canvas.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 100 }));
    flushSync();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_050_000, 0);
  });

  it('keeps the waterfall tap at exactly one command when the browser follows with a native click', () => {
    const { target } = mountPanorama(panoramaProjection());
    const { waterfall } = prepareGeometry(target);
    const canvas = waterfall.querySelector('canvas')!;
    pointer(canvas, 'pointerdown', 22, 100);
    pointer(canvas, 'pointerup', 22, 100);
    canvas.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 100 }));
    flushSync();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledOnce();
  });

  it('emits only the pan for an above-threshold spectrum drag followed by the native click', () => {
    const { target } = mountPanorama(panoramaProjection());
    const { spectrum } = prepareGeometry(target);
    const canvas = spectrum.querySelector('canvas')!;
    pointer(canvas, 'pointerdown', 23, 100);
    pointer(canvas, 'pointermove', 23, 120);
    pointer(canvas, 'pointerup', 23, 120);
    canvas.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 120 }));
    flushSync();
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(2);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledWith(14_040_000, 0);
  });

  it('resets the panorama while retaining waterfall history when the span changes mid-animation', async () => {
    const clearSpy = vi.spyOn(WaterfallRenderer.prototype, 'clear');
    try {
      const { target, props } = mountPanorama(panoramaProjection());
      props.set('projection', panoramaProjection(14_050_000, 50_000, 1, 1_000));
      authorityHarness.state.current = authority({ frequencyHz: 14_051_000 });
      refreshSpectrumAuthority(); flushSync();
      await vi.waitFor(() => expect(recordedShifts().some((v) => v > 0)).toBe(true));
      props.set('projection', panoramaProjection(14_100_000, 100_000, 2));
      authorityHarness.state.current = authority({ frequencyHz: 14_100_000 });
      refreshSpectrumAuthority(); flushSync();
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(0));
      expect(clearSpy).not.toHaveBeenCalled();
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    } finally {
      clearSpy.mockRestore();
    }
  });

  it('initializes the effective viewport before the first row is written (first mount)', async () => {
    const updateSpy = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
    const pushSpy = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    try {
      const { target, props } = mountPanorama(panoramaProjection());
      props.set('projection', panoramaProjection(14_051_000, 50_000, 2));
      authorityHarness.state.current = authority({ frequencyHz: 14_051_000 });
      refreshSpectrumAuthority(); flushSync();
      // MOR-4206: the row is written from the waterfall's rAF paint now.
      await vi.waitFor(() => expect(pushSpy).toHaveBeenCalled());
      const binding = bindingOrders(updateSpy, 14_050_000, 0);
      expect(binding.length).toBeGreaterThan(0);
      expect(Math.min(...binding)).toBeLessThan(pushSpy.mock.invocationCallOrder[0]!);
      // No update ever binds a stale zero center to a real span.
      expect(updateSpy.mock.calls.filter((call) => call[0]?.centerHz === 0 && (call[0]?.spanHz ?? 0) > 0)).toHaveLength(0);
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(0));
    } finally {
      updateSpy.mockRestore();
      pushSpy.mockRestore();
    }
  });

  it('binds recentered frame geometry to pixels before the row is written (real component path)', async () => {
    const updateSpy = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
    const pushSpy = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    let panoramaNow = 0;
    vi.stubGlobal('performance', { now: () => panoramaNow });
    try {
      const { target, props } = mountPanorama(panoramaProjection());
      // Ordinary live-spaced deliveries establish the paint history the
      // asserted recentered row below follows.
      for (let sequence = 2; sequence <= 5; sequence += 1) {
        panoramaNow += 83;
        props.set('projection', panoramaProjection(14_050_000, 50_000, sequence)); flushSync();
      }
      panoramaNow += 83;
      props.set('projection', panoramaProjection(14_050_000, 50_000, 6, 1_000));
      authorityHarness.state.current = authority({ frequencyHz: 14_051_000 });
      refreshSpectrumAuthority(); flushSync();
      panoramaNow += 140;
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(1_000));
      updateSpy.mockClear(); pushSpy.mockClear();
      panoramaNow += 83;
      props.set('projection', panoramaProjection(14_051_000, 50_000, 7)); flushSync();
      // MOR-4206: the row is written from the waterfall's rAF paint now.
      await vi.waitFor(() => expect(pushSpy).toHaveBeenCalled());
      const binding = bindingOrders(updateSpy, 14_051_000, 0);
      expect(binding.length).toBeGreaterThan(0);
      expect(Math.min(...binding)).toBeLessThan(pushSpy.mock.invocationCallOrder.at(-1)!);
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    } finally {
      vi.unstubAllGlobals();
      updateSpy.mockRestore();
      pushSpy.mockRestore();
    }
  });

  it('keeps the FIX marker proportional with no panorama shift', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_025_000, scopeControls: testScopeControls(1) });
    const target = mountPanel();
    emitFrame({ mode: 1 });
    expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('25%');
    await vi.waitFor(() => expect(spectrumRendererHarness.render).toHaveBeenCalled());
    expect(spectrumRendererHarness.lastOptions.panoramaShiftHz).toBe(0);
    expect(spectrumRendererHarness.lastOptions.scopeMode).toBe(1);
  });

  // MOR-2464 follow-up — the optimistic leg: while a `set_freq` intent is in
  // flight for the scoped receiver (through ack, until the radio's own
  // observation confirms it), the panorama chases the pending target instead
  // of waiting for the confirmed tuple to move. Display-only.
  describe('optimistic pending target', () => {
    it('starts gliding toward a pending set_freq target before the confirmed frequency moves', async () => {
      const advancePanorama = stubPanoramaClock();
      try {
        const initial = panoramaProjection();
        const { target, props } = mountPanorama(initial);
        setPendingFrequency(0, 14_051_000);
        flushSync();
        expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
        // 40 ms into the 100 ms settle band — the deterministic intermediate.
        await advancePanorama(40);
        await vi.waitFor(() => expect(recordedShifts().some((v) => v > 0 && v < 1_000)).toBe(true));
        await advancePanorama(100);
        await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(1_000));
        expect(props.get('projection')).toBe(initial);
        expect(handlerHarness.vfo.onFreqChange).not.toHaveBeenCalled();
        expect(mockRuntime.send).not.toHaveBeenCalled();
      } finally {
        vi.unstubAllGlobals();
      }
    });

    it('retargets a rapid pending reversal while the observed frequency stays stale', async () => {
      // MOR-2714: see `stubPanoramaClock`.
      const advancePanorama = stubPanoramaClock();
      try {
        const { target } = mountPanorama(panoramaProjection());
        setPendingFrequency(0, 14_051_000);
        flushSync();
        // 40 ms into the 100 ms settle band — the deterministic intermediate.
        await advancePanorama(40);
        await vi.waitFor(() => expect(recordedShifts().some((v) => v > 0 && v < 1_000)).toBe(true));
        setPendingFrequency(0, 14_049_000);
        flushSync();
        // Past the band: the reversal settles on the new target.
        await advancePanorama(100);
        await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(-1_000));
        expect(Math.max(...recordedShifts().map(Math.abs))).toBeLessThanOrEqual(1_000);
        expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
      } finally {
        vi.unstubAllGlobals();
      }
    });

    it('does not bounce toward the stale confirmed value while the pending target survives an ack', async () => {
      const advancePanorama = stubPanoramaClock();
      try {
        const { target, props } = mountPanorama(panoramaProjection());
        setPendingFrequency(0, 14_051_000);
        flushSync();
        // 40 ms into the 100 ms settle band — the deterministic intermediate.
        await advancePanorama(40);
        await vi.waitFor(() => expect(recordedShifts().some((v) => v > 0 && v < 1_000)).toBe(true));
        // A late frame still observes the pre-tune frequency while the command
        // is only acknowledged — the accessor keeps returning the pending
        // target, so the viewport must keep gliding, never fall back.
        props.set('projection', panoramaProjection(14_050_000, 50_000, 2));
        flushSync();
        await advancePanorama(100);
        await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(1_000));
        const shifts = recordedShifts();
        const firstMoving = shifts.findIndex((v) => v > 0);
        expect(shifts.slice(firstMoving).every((v) => v > 0)).toBe(true);
        expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
      } finally {
        vi.unstubAllGlobals();
      }
    });

    it('falls back to the observed frequency when the pending target clears', async () => {
      const { target } = mountPanorama(panoramaProjection());
      setPendingFrequency(0, 14_051_000);
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(1_000));
      setPendingFrequency(0, null);
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(0));
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    });

    it('ignores a pending target scoped to the other receiver', async () => {
      const { target } = mountPanorama(panoramaProjection());
      setPendingFrequency(1, 14_051_000);
      flushSync();
      await new Promise((resolve) => setTimeout(resolve, 40));
      expect(recordedShifts().every((v) => v === 0)).toBe(true);
      // Authority switches to SUB: a MAIN-scoped pending must not move it.
      setPendingFrequency(1, null);
      setPendingFrequency(0, 14_052_000);
      // MOR-4451: the switch is receiver-only — the observed frequency stays
      // put so the confirmed leg (and the viewport) does not move with it.
      authorityHarness.state.current = authority({ receiver: 1, frequencyHz: 14_050_000 });
      refreshSpectrumAuthority();
      flushSync();
      emitFrame({ receiver: 1 });
      await new Promise((resolve) => setTimeout(resolve, 40));
      expect(recordedShifts().filter((v) => v !== 0)).toHaveLength(0);
      // Sanity: the SUB-scoped pending does drive the SUB-authority viewport.
      setPendingFrequency(0, null);
      setPendingFrequency(1, 14_053_000);
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(3_000));
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    });
  });

  // MOR-2464 follow-up — the display-only tuning-burst latch: while local
  // gesture intent is live (repeated arrows/wheel/clicks), the viewport
  // chases the accumulator's per-gesture target — including paced-unsent
  // steps — and intermediate confirmed observations plus the pending
  // accessor's post-ack drop cannot pull it back mid-gesture. After the
  // burst ends the pending lifecycle remains the fallback, then confirmed
  // truth.
  describe('tuning burst target', () => {
    it('shields the glide when a mid-gesture observation drops the pending latch on an intermediate value', async () => {
      const { target, props } = mountPanorama(panoramaProjection());
      setTuningBurstFrequency(0, 14_051_000);
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().some((v) => v > 0 && v < 1_000)).toBe(true));
      // The radio's own poll observes freqHz past the last ack boundary, so
      // `getPendingFrequencyHz` drops to null while the confirmed tuple
      // still carries an intermediate value — the exact handoff gap. The
      // burst latch must keep the viewport on the gesture target.
      setPendingFrequency(0, null);
      props.set('projection', panoramaProjection(14_050_000, 50_000, 2));
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(1_000));
      const shifts = recordedShifts();
      const firstMoving = shifts.findIndex((v) => v > 0);
      expect(shifts.slice(firstMoving).every((v) => v > 0)).toBe(true);
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    });

    it('prefers the paced-unsent burst target over the older emitted pending value', async () => {
      // MOR-2743: see `stubPanoramaClock` (quick run 36340105991 lost the
      // intermediate frame once).
      const advancePanorama = stubPanoramaClock();
      try {
        const { target } = mountPanorama(panoramaProjection());
        setPendingFrequency(0, 14_051_000);
        setTuningBurstFrequency(0, 14_052_000);
        flushSync();
        // 40 ms into the 100 ms settle band — the deterministic intermediate.
        await advancePanorama(40);
        await vi.waitFor(() => expect(recordedShifts().some((v) => v > 0 && v < 2_000)).toBe(true));
        // Past the band: the viewport settles on the paced-unsent target.
        await advancePanorama(100);
        await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(2_000));
        expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
      } finally {
        vi.unstubAllGlobals();
      }
    });

    it('retargets a rapid burst reversal while observations stay stale', async () => {
      const { target } = mountPanorama(panoramaProjection());
      setTuningBurstFrequency(0, 14_051_000);
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().some((v) => v > 0 && v < 1_000)).toBe(true));
      setTuningBurstFrequency(0, 14_049_000);
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(-1_000));
      expect(Math.max(...recordedShifts().map(Math.abs))).toBeLessThanOrEqual(1_000);
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    });

    it('reconciles through pending after the burst ends, then to confirmed', async () => {
      const { target } = mountPanorama(panoramaProjection());
      setTuningBurstFrequency(0, 14_051_000);
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(1_000));
      // Burst hold elapsed: pending (the last emitted command) keeps the
      // viewport parked at the same target — no bounce.
      setPendingFrequency(0, 14_051_000);
      setTuningBurstFrequency(0, null);
      flushSync();
      await new Promise((resolve) => setTimeout(resolve, 60));
      expect(recordedShifts().at(-1)).toBe(1_000);
      // Pending resolves: confirmed observed truth takes over.
      setPendingFrequency(0, null);
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(0));
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    });

    it('drops the displayed burst reactively when a paced flush emits an already-failed lifecycle', async () => {
      vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
      const emitted: { status: string }[] = [];
      const acc = createTuningAccumulator({
        emit: () => {
          const lifecycle = emitted.length === 0 ? { status: 'pending' } : { status: 'failed' };
          emitted.push(lifecycle);
          return lifecycle;
        },
        paceMs: 500, quietWindowMs: 4_000, visualHoldMs: 5_000,
      });
      try {
        const { target } = mountPanorama(panoramaProjection());
        acc.step(0, 14_050_000, 14_051_000, 1);
        acc.step(0, 14_050_000, 14_051_000, 1);
        await vi.advanceTimersByTimeAsync(250);
        expect(emitted).toHaveLength(1);
        expect(recordedShifts().at(-1)).toBe(2_000);
        // Keep the scope live while the paced command fails and the glide settles.
        emitFrame();
        await vi.advanceTimersByTimeAsync(400);
        expect(emitted).toHaveLength(2);
        expect(target.querySelector('.scope-waiting-dot')).toBeNull();
        expect(recordedShifts().at(-1)).toBe(0);
      } finally {
        acc.cancel();
        vi.useRealTimers();
      }
    });

    it('ignores a burst target scoped to the other receiver', async () => {
      const { target } = mountPanorama(panoramaProjection());
      setTuningBurstFrequency(1, 14_051_000);
      flushSync();
      await new Promise((resolve) => setTimeout(resolve, 40));
      expect(recordedShifts().every((v) => v === 0)).toBe(true);
      // Authority switches to SUB with no SUB-scoped burst: a MAIN-scoped
      // burst must not move it...
      setTuningBurstFrequency(1, null);
      setTuningBurstFrequency(0, 14_052_000);
      // MOR-4451: the switch is receiver-only — the observed frequency stays
      // put so the confirmed leg (and the viewport) does not move with it.
      authorityHarness.state.current = authority({ receiver: 1, frequencyHz: 14_050_000 });
      refreshSpectrumAuthority();
      flushSync();
      emitFrame({ receiver: 1 });
      await new Promise((resolve) => setTimeout(resolve, 40));
      expect(recordedShifts().filter((v) => v !== 0)).toHaveLength(0);
      // ...while a SUB-scoped burst does drive the SUB-authority viewport.
      setTuningBurstFrequency(0, null);
      setTuningBurstFrequency(1, 14_053_000);
      flushSync();
      await vi.waitFor(() => expect(recordedShifts().at(-1)).toBe(3_000));
      expect(target.querySelector<HTMLElement>('.tune-line')!.style.left).toBe('50%');
    });
  });
});

describe('SpectrumPanel scope handle hover-intent CSS (MOR-2562)', () => {
  const style = spectrumPanelSource.slice(spectrumPanelSource.indexOf('<style>'));

  it('draws the passband handle only on hover intent and drag', () => {
    // At rest the handle's ::before is not visible: opacity 0 over the full
    // zone height — the hit zone and cursor live on the element itself.
    expect(style).toMatch(
      /\.passband-resize-zone::before\s*\{[^}]*top:\s*0;[^}]*bottom:\s*0;[^}]*width:\s*1px;[^}]*opacity:\s*0;/,
    );
    // Hover lights the 1 px translucent line only after the ~200 ms intent
    // delay; the delay sits on the hover state so leaving is immediate.
    expect(style).toMatch(
      /\.passband-resize-zone:hover::before\s*\{[^}]*opacity:\s*0\.45;[^}]*transition-delay:\s*200ms;/,
    );
    // The drag state is the 2 px line at 80 % with no delay.
    expect(style).toMatch(
      /\.passband-resize-zone\.active::before\s*\{[^}]*width:\s*2px;[^}]*opacity:\s*0\.8;[^}]*transition-delay:\s*0s;/,
    );
    // Cascade precedence: the value checks above stay green even if .active
    // is moved above :hover, so pin the order itself — while hovering and
    // dragging at once, the .active rule must win over :hover.
    expect(style).toContain('.passband-resize-zone:hover::before');
    expect(style).toContain('.passband-resize-zone.active::before');
    expect(style.indexOf('.passband-resize-zone.active::before')).toBeGreaterThan(
      style.indexOf('.passband-resize-zone:hover::before'),
    );
    // Leaving must stay immediate: the rest rule's transition carries no
    // delay — only the :hover rule above may set a transition-delay.
    const handleRest = style.match(/\.passband-resize-zone::before\s*\{([^}]*)\}/)?.[1] ?? '';
    expect(handleRest).toMatch(/transition:\s*opacity 0\.15s ease;/);
    expect(handleRest).not.toContain('transition-delay');
    // The old always-on handle decorations are gone: no dark outline, no
    // brightness filter, no partial-height grip. The absence checks run on
    // the passband zone's own rule blocks only — an unrelated brightness
    // filter elsewhere in the panel's style block is allowed.
    const handleRules = style.match(/\.passband-resize-zone[^{]*\{[^}]*\}/g) ?? [];
    expect(handleRules.length).toBeGreaterThan(0);
    for (const rule of handleRules) {
      expect(rule).not.toMatch(/brightness\(/);
    }
    expect(style).not.toMatch(/\.passband-resize-zone[^{]*::before\s*\{[^}]*box-shadow/);
    expect(style).not.toMatch(/\.passband-resize-zone::before\s*\{[^}]*top:\s*18%/);
  });

  it('fades the split separator through a hover-intent accent line, not the solid bar', () => {
    // The faint 2 px structural rest stripe stays on the element itself.
    expect(style).toMatch(
      /\.spectrum-split-separator\s*\{[^}]*var\(--panel-border\) 3px,\s*var\(--panel-border\) 5px,/,
    );
    // The overlay line is invisible at rest and pinned to the rest stripe's
    // row on whole pixels — no transform, so no half-pixel blur.
    expect(style).toMatch(
      /\.spectrum-split-separator::after\s*\{[^}]*top:\s*4px;[^}]*height:\s*1px;[^}]*background:\s*var\(--accent, var\(--panel-border\)\);[^}]*opacity:\s*0;/,
    );
    expect(style).toMatch(
      /\.spectrum-split-separator:hover::after\s*\{[^}]*opacity:\s*0\.45;[^}]*transition-delay:\s*200ms;/,
    );
    expect(style).toMatch(
      /\.spectrum-split-separator\.active::after\s*\{[^}]*top:\s*3px;[^}]*height:\s*2px;[^}]*opacity:\s*0\.8;[^}]*transition-delay:\s*0s;/,
    );
    // Cascade precedence: the .active rule must come after :hover so the
    // drag line wins while both states apply.
    expect(style).toContain('.spectrum-split-separator:hover::after');
    expect(style).toContain('.spectrum-split-separator.active::after');
    expect(style.indexOf('.spectrum-split-separator.active::after')).toBeGreaterThan(
      style.indexOf('.spectrum-split-separator:hover::after'),
    );
    // Leaving must stay immediate: the rest rule's transition carries no
    // delay — only the :hover rule above may set a transition-delay.
    const dividerRest = style.match(/\.spectrum-split-separator::after\s*\{([^}]*)\}/)?.[1] ?? '';
    expect(dividerRest).toMatch(/transition:\s*opacity 0\.15s ease;/);
    expect(dividerRest).not.toContain('transition-delay');
    // The old solid 4 px accent bar (shared :hover/.active background) is gone.
    expect(style).not.toMatch(
      /\.spectrum-split-separator:hover,\s*\.spectrum-split-separator\.active\s*\{/,
    );
  });
});

// MOR-3631 — the production region-selection wiring. A region click in the
// real SpectrumToolbar must reach the real BandPlanOverlay through
// the shared band-plan-region state and SpectrumPanel's
// `region={bandPlanRegion}`, and the overlay must then show the new region's
// segments at an unchanged viewport. The fetch backend answers with
// `fixtures/band-plan-responses.json`, the bodies the real server handlers
// return (recorded and kept current by the Python real-handler replay
// `tests/test_band_plan_response_goldens.py`). Deleting either binding leaves
// the overlay on the previous region's segments and fails this test.
describe('SpectrumPanel band-plan region wiring (MOR-3631)', () => {
  interface GoldenSegment { start: number; end: number; label: string; notes?: string | null }
  type GoldenBody = { segments: GoldenSegment[] };
  const goldens = bandPlanGoldens as unknown as {
    layers: unknown;
    config: Record<string, unknown>;
    configPost: Record<string, unknown>;
    segments: Record<string, GoldenBody>;
  };
  const VIEW = { startFreq: 145_800_000, endFreq: 146_200_000 };
  const WINDOW = '145600000-146400000'; // viewport +/- 50 %, what the overlay requests
  const ok = (body: unknown) => ({ ok: true, json: async () => body }) as Response;
  const titlesFor = (region: string) =>
    goldens.segments[`${region}|${WINDOW}`].segments
      .filter((seg) => seg.end > VIEW.startFreq && seg.start < VIEW.endFreq)
      .map((seg) => seg.notes ?? seg.label);
  const overlayTitles = (target: HTMLElement) =>
    Array.from(target.querySelectorAll('.bandplan-overlay .band-segment'))
      .map((el) => el.getAttribute('title'));

  afterEach(() => {
    vi.unstubAllGlobals();
    resetBandPlanRegionForTests();
  });

  it.each(['unhosted', 'hosted'] as const)('a %s toolbar region click refetches and re-renders the overlay', async (placement) => {
    let serverRegion = 'US';
    const segmentUrls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/v1/band-plan/layers') return ok(goldens.layers);
      if (url === '/api/v1/band-plan/config') {
        if (init?.method === 'POST') {
          serverRegion = JSON.parse(String(init.body)).region;
          return ok(goldens.configPost[serverRegion]);
        }
        return ok(goldens.config[serverRegion]);
      }
      if (url.startsWith('/api/v1/band-plan/segments?')) {
        segmentUrls.push(url);
        const key = /start=(\d+)&end=(\d+)/.exec(url)!;
        const body = goldens.segments[`${serverRegion}|${key[1]}-${key[2]}`];
        if (!body) throw new Error(`no golden for ${serverRegion} ${url}`);
        return ok(body);
      }
      return { ok: false, status: 404 } as Response;
    }));

    // FIX frames: the observed readback says FIX too.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(1) });
    const scopeControls = createRawSnippet<[boolean | undefined, MoreScreenSnippet | undefined, Snippet | undefined]>(
      (_allowBare, screenGroup, rowTail) => ({
        render: () => '<div></div>',
        setup(element) {
          const surface = mount(ScopeControlsSurface, {
            target: element,
            props: {
              view: withScopeControls(topologyFixtures['1/single']),
              moreScreen: screenGroup(), rowTail: rowTail(),
            },
          });
          return () => { void unmount(surface); };
        },
      }),
    );
    const target = mountPanel(placement === 'hosted' ? { hideScopeControls: true, scopeControls } : {});
    emitFrame({ mode: 1, ...VIEW });

    // US baseline: the overlay shows the golden US segments for the viewport.
    await vi.waitFor(() => {
      expect(overlayTitles(target)).toEqual(titlesFor('US'));
    }, { timeout: 3000 });
    expect(titlesFor('US')).not.toEqual(titlesFor('IARU-R1'));
    const fetchesBefore = segmentUrls.length;
    const urlBefore = segmentUrls.at(-1);

    let r1: HTMLButtonElement | undefined;
    if (placement === 'hosted') {
      target.querySelector<HTMLButtonElement>('[data-testid="scope-more"]')!.click();
      flushSync();
      const bands = target.querySelector<HTMLDetailsElement>('[data-testid="scope-more-section-bands"]')!;
      bands.querySelector('summary')!.click();
      await vi.waitFor(() => {
        r1 = [...bands.querySelectorAll<HTMLButtonElement>('.region-key')]
          .find((btn) => btn.textContent?.trim() === 'Region 1 · Europe, Africa, Russia');
        expect(r1).toBeDefined();
      });
    } else {
      await vi.waitFor(() => {
        expect(target.querySelector('.layer-toggle-btn')).not.toBeNull();
      }, { timeout: 3000 });
      target.querySelector<HTMLButtonElement>('.layer-toggle-btn')!.click();
      flushSync();
      r1 = [...target.querySelectorAll<HTMLButtonElement>('.region-btn')]
        .find((btn) => btn.textContent?.trim() === 'IARU-R1');
    }
    expect(r1).toBeDefined();
    r1!.click();

    await vi.waitFor(() => {
      expect(overlayTitles(target)).toEqual(titlesFor('IARU-R1'));
    }, { timeout: 3000 });
    // One refetch for the switch (same viewport), and no loop afterwards.
    expect(segmentUrls.length).toBe(fetchesBefore + 1);
    expect(segmentUrls.at(-1)).toBe(urlBefore);
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(segmentUrls.length).toBe(fetchesBefore + 1);
  });
  it('the panel and its toolbar read the band-plan config with one request', async () => {
    const configReads: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/v1/band-plan/layers') return ok(goldens.layers);
      if (url === '/api/v1/band-plan/config') {
        configReads.push(url);
        return ok(goldens.config['IARU-R3']);
      }
      return ok({ segments: [], plansLoaded: false });
    }));

    // FIX frames: the observed readback says FIX too.
    authorityHarness.state.current = authority({ scopeControls: testScopeControls(1) });
    const target = mountPanel();
    emitFrame({ mode: 1, ...VIEW });
    await vi.waitFor(() => {
      expect(target.querySelector('.layer-toggle-btn')).not.toBeNull();
    }, { timeout: 3000 });
    await new Promise((resolve) => setTimeout(resolve, 200));

    expect(configReads).toHaveLength(1);
  });

  // The production portrait layout (MobileRadioLayout) mounts the panel with
  // `hideToolbar`, so the toolbar never runs. The effective region must still
  // come from the server's band-plan config (the same state the toolbar
  // shows), or a failed segment request falls back to the local ARRL/US copy
  // while an IARU-R3 install is configured.
  describe('with the toolbar hidden (portrait layout)', () => {
    const SIXTY_M = { startFreq: 5_380_000, endFreq: 5_390_000 };

    async function mountHidden(config: () => Response | Promise<Response>) {
      const segmentUrls: string[] = [];
      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/v1/band-plan/layers') return ok(goldens.layers);
        if (url === '/api/v1/band-plan/config') return config();
        if (url.startsWith('/api/v1/band-plan/segments?')) {
          segmentUrls.push(url);
          return { ok: false, status: 500 } as Response;
        }
        return { ok: false, status: 404 } as Response;
      }));
      authorityHarness.state.current = authority({ scopeControls: testScopeControls(1) });
      const target = mountPanel({ hideToolbar: true });
      emitFrame({ mode: 1, ...SIXTY_M });
      expect(target.querySelector('.layer-toggle-btn')).toBeNull();
      await vi.waitFor(() => {
        expect(segmentUrls.length).toBeGreaterThan(0);
      }, { timeout: 3000 });
      // Let the failed request settle and the overlay re-render.
      await new Promise((resolve) => setTimeout(resolve, 300));
      flushSync();
      return target;
    }
    const labels = (target: HTMLElement) =>
      Array.from(target.querySelectorAll('.bandplan-overlay .band-segment'))
        .map((el) => el.getAttribute('aria-label'));

    it('control: a US config with a failed segment request still shows the local US copy', async () => {
      const target = await mountHidden(() => ok(goldens.config['US']));
      expect(labels(target)).toContain('PHONE');
    });

    it('an IARU-R3 config with a failed segment request shows nothing', async () => {
      const target = await mountHidden(() => ok(goldens.config['IARU-R3']));
      expect(labels(target)).toEqual([]);
    });

    it('an unreachable config never authorises the US copy', async () => {
      const target = await mountHidden(() => ({ ok: false, status: 503 }) as Response);
      expect(labels(target)).toEqual([]);
    });
  });
});

describe('scope negotiation refusal (MOR-4274)', () => {
  it('keeps the mounted spectrum advancing after refusal and SUB-only traffic', async () => {
    const target = mountPanel();
    emitFrame({ pixels: new Uint8Array([20, 40, 60]), sequence: 1 });
    await flushWaterfallPaint();
    const canvas = target.querySelector('.spectrum-area canvas');
    expect(canvas).not.toBeNull();
    scopeControllerHarness.stream('hardware').handleMessage({ type: 'error', message: 'View negotiation refused' });
    flushSync();
    for (let sequence = 2; sequence < 5; sequence += 1) {
      emitFrame({ receiver: 1, sequence });
      await flushWaterfallPaint();
      spectrumRendererHarness.render.mockClear();
      const pixels = new Uint8Array([20 * sequence, 40, 60]);
      emitFrame({ pixels, sequence });
      await flushWaterfallPaint();
      expect(target.querySelector('.spectrum-area canvas')).toBe(canvas);
      expect(spectrumRendererHarness.render).toHaveBeenCalled();
      expect([...spectrumRendererHarness.render.mock.calls.at(-1)![1]]).toEqual([...pixels]);
    }
    scopeControllerHarness.stream('hardware').clearMode();
    flushSync();
    expect(target.querySelector('.spectrum-area canvas')).toBeNull();
  });

  it('shows the refusal through panel status alongside the live scope', async () => {
    const target = mountPanel();
    emitFrame(); await flushWaterfallPaint();
    const stream = scopeControllerHarness.stream('hardware');
    stream.handleMessage({ type: 'error', message: 'View negotiation refused' });
    flushSync();
    expect(target.querySelector('[data-testid="toolbar-scope-status"]')?.textContent).toContain('Scope view refused');
    expect(target.querySelector('[data-testid="toolbar-scope-status"]')?.textContent).toContain('View negotiation refused');
    expect(target.querySelector('.spectrum-area canvas')).not.toBeNull();
    const request = stream.subscription!;
    feedReply(stream, 'seq0-follow-100k-at-14050');
    flushSync();
    expect(target.textContent).not.toContain('Scope view refused');
  });
});

describe('golden wire through actual WebSocket transport (MOR-4270)', () => {
  it('paints panel, LCD pixels and audio overlays from producer bytes with unchanged buffers', async () => {
    const previousController = scopeControllerHarness;
    const channels = new Map<string, WsChannel>();
    const sockets: FakeSocket[] = [];
    class FakeSocket {
      static readonly OPEN = 1;
      static readonly CONNECTING = 0;
      static readonly CLOSED = 3;
      readyState = 0;
      protocol = '';
      binaryType = '';
      onopen: ((event: Event) => void) | null = null;
      onmessage: ((event: MessageEvent) => void) | null = null;
      onclose: ((event: CloseEvent) => void) | null = null;
      onerror: ((event: Event) => void) | null = null;
      constructor(readonly url: string) { sockets.push(this); }
      send() {}
      open() { this.readyState = 1; this.onopen?.(new Event('open')); }
      receive(buffer: ArrayBuffer) { this.onmessage?.(new MessageEvent('message', { data: buffer })); }
      close() { this.readyState = 3; this.onclose?.(new CloseEvent('close', { code: 1000, wasClean: true })); }
    }
    vi.stubGlobal('WebSocket', FakeSocket);
    vi.stubGlobal('ResizeObserver', class {
      constructor(private readonly callback: ResizeObserverCallback) {}
      observe(target: Element) { this.callback([{ target, contentRect: { width: 800, height: 200 } } as ResizeObserverEntry], this as unknown as ResizeObserver); }
      unobserve() {}
      disconnect() {}
    });
    const sessionMode = vi.spyOn(controllerClient, 'sessionMode', 'get').mockReturnValue(false);
    const protocols = vi.spyOn(controllerClient, 'protocols').mockReturnValue([]);
    scopeControllerHarness = new ScopeController((name) => {
      let channel = channels.get(name);
      if (!channel) { channel = new WsChannel(false); channels.set(name, channel); }
      return channel;
    });
    try {
      const goldenState = structuredClone(IC7300_STATE);
      goldenState.main!.filterWidth = 2400;
      goldenState.main!.freqHz = 14_050_000;
      goldenState.main!.activeSlot = null;
      expect(goldenState.fieldStatus?.['main.activeSlot'].observed).toBe(false);
      runtimeHarness.state.currentState = goldenState;
      runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
      const hardwareStream = scopeControllerHarness.stream('hardware');
      const realSubscribe = hardwareStream.subscribe.bind(hardwareStream);
      const sinkBuffers: Array<ArrayBufferLike | null> = [];
      vi.spyOn(hardwareStream, 'subscribe').mockImplementation((sink) => realSubscribe((frame, key) => {
        sinkBuffers.push(frame.pixels?.buffer ?? null); sink(frame, key);
      }));
      const target = mountPanel();
      const lcdTarget = document.createElement('div'); document.body.append(lcdTarget);
      components.push(mount(PanadapterDisplay, { target: lcdTarget, props: {
        model: projectPeerSplitDisplay(toRadioViewModel(goldenState, runtimeHarness.state.currentCaps as typeof IC7300_CAPABILITIES)!),
        scopeStream: scopeControllerHarness.stream('hardware'),
        audioScopeStream: scopeControllerHarness.stream('audio_fft'),
      } }));
      const audioTarget = document.createElement('div'); document.body.append(audioTarget);
      components.push(mount(AudioSpectrumPanel, { target: audioTarget }));
      flushSync();
      expect(sockets).toHaveLength(1);
      const hardwareSocket = sockets[0];
      hardwareSocket.open(); flushSync();
      const radioWire = scopeWire({ sourceId: 'radio', pixels: new Uint8Array([0, 64, 128, 255]) });
      const audioWire = scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null, viewStartHz: 7_100_000, viewEndHz: 7_103_000, pixels: new Uint8Array([1, 127, 254]) });
      hardwareSocket.receive(radioWire); hardwareSocket.receive(audioWire); flushSync();
      await flushWaterfallPaint(); flushSync(); await flushWaterfallPaint();
      expect(spectrumRendererHarness.render).toHaveBeenCalled();
      const panelPixels = spectrumRendererHarness.render.mock.calls.at(-1)![1];
      expect(panelPixels.buffer).toBe(radioWire);
      expect(panelPixels.byteOffset).toBe(56 + 'radio'.length);
      expect(sinkBuffers).toHaveLength(2);
      expect(sinkBuffers.every((buffer) => buffer === radioWire)).toBe(true);
      expect([...panelPixels]).toEqual([0, 64, 128, 255]);
      expect(target.querySelector('.passband-overlay')).not.toBeNull();
      expect(lcdTarget.querySelector('[data-testid="panadapter-display"]')).not.toBeNull();
      expect(lcdTarget.querySelector('[data-display-slot="selected"]')?.getAttribute('data-column-activity')).toBe('active');
      expect(lcdTarget.querySelector('[data-display-slot="unselected"]')?.getAttribute('data-column-activity')).toBe('inactive');
      expect(lcdTarget.querySelector('[data-rf-mode="live"]')).not.toBeNull();
      expect([...lcdTarget.querySelectorAll('[data-rf-sample]')].map((node) => Number(node.getAttribute('data-rf-sample')))).toEqual([0, 64, 128, 255]);
      expect(lcdTarget.querySelectorAll('[data-axis-frequency]')).toHaveLength(5);
      expect(audioPaint).toHaveBeenCalled();
      const audioState = audioPaint.mock.calls.at(-1)![3];
      expect(audioState.pixels.buffer).toBe(audioWire);
      expect([...audioState.pixels]).toEqual([1, 127, 254]);
      expect(audioState.bandwidth).toBe(3_000);
      expect(audioState.filterWidth).toBe(2_400);
      // Without a projection, the 800 px audio axis places zero at its centre.
      const zeroLabel = (noopCanvas.fillText as Mock).mock.calls.find((call: unknown[]) => call[0] === '0');
      expect(zeroLabel).toEqual(['0', 400, 197]);
      runtimeHarness.state.currentCaps = { ...runtimeHarness.state.currentCaps as typeof IC7300_CAPABILITIES, scopeSource: 'audio_fft' };
      const centralAudio = mountPanel();
      expect(centralAudio.querySelector('.audio-source-label')).not.toBeNull();
      hardwareSocket.receive(audioWire); flushSync(); await flushWaterfallPaint();
      const centralPixels = spectrumRendererHarness.render.mock.calls.at(-1)![1];
      expect(centralPixels.buffer).toBe(audioWire);
      expect(centralPixels.byteOffset).toBe(56 + 'audio_fft'.length);
      expect([...centralPixels]).toEqual([1, 127, 254]);
      expect(spectrumRendererHarness.lastOptions).toMatchObject({ sampleOffset: 1, sampleAmplitudeMax: 160 });

    } finally {
      for (const component of components.splice(0)) unmount(component);
      for (const channel of channels.values()) channel.disconnect();

      scopeControllerHarness = previousController;
      sessionMode.mockRestore(); protocols.mockRestore();
      vi.unstubAllGlobals();
    }
  });
});

describe('review corrections for requested View and sample retirement', () => {
  let previousMatchMedia: typeof window.matchMedia;
  beforeEach(() => {
    previousMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockReturnValue({ matches: true, addEventListener: noop, removeEventListener: noop });
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    authorityHarness.state.current = authority({ frequencyHz: 14_050_000 });
  });
  afterEach(() => { window.matchMedia = previousMatchMedia; });

  async function selectView(view: { startHz: number; endHz: number }, frequencyHz = 14_050_000, frameMode = 0) {
    const presets = await import('$lib/runtime/scope-presets');
    const spy = vi.spyOn(presets, 'scopePresets').mockReturnValue([{ kind: 'band', label: 'Requested segment', view }]);
    authorityHarness.state.current = authority({ frequencyHz, scopeControls: testScopeControls(frameMode) });
    const target = mountPanel(); emitFrame({ pixels: new Uint8Array(100).fill(80), mode: frameMode }); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.click();
    flushSync(); await flushWaterfallPaint();
    return { target, restore: () => spy.mockRestore() };
  }
  const requested = (target: HTMLElement) => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view;

  it('excludes the native carrier from a requested segment without painting a clamped marker', async () => {
    // MOR-4387: in CENTER scope a pin retires as soon as the confirmed VFO
    // leaves it, so a requested segment excluding the carrier is reachable
    // only in FIX scope, where the radio owns the fixed window.
    const { target, restore } = await selectView({ startHz: 14_000_000, endHz: 14_040_000 }, 14_050_000, 1);
    try {
      expect(spectrumRendererHarness.lastOptions).toMatchObject({ spanHz: 40_000, tuneHz: 0, showTuneIndicator: false });
      expect(target.querySelector('.waterfall-content .tune-line')).toBeNull();
      expect(target.querySelector('.passband-overlay')).toBeNull();
    } finally { restore(); }
  });

  it('includes an uncovered carrier while mapping only actual source columns in the wider View', async () => {
    const { target, restore } = await selectView({ startHz: 14_000_000, endHz: 14_300_000 }, 14_200_000);
    try {
      const { renderSpectrum } = await vi.importActual<typeof import('$lib/renderers/spectrum-renderer')>('$lib/renderers/spectrum-renderer');
      const ctx = { ...noopCanvas, setLineDash: noop, lineTo: vi.fn(), moveTo: vi.fn() };
      const options = spectrumRendererHarness.lastOptions;
      recordCanvasLayers(ctx as unknown as CanvasRenderingContext2D);
      renderSpectrum(ctx as unknown as CanvasRenderingContext2D, new Uint8Array(100).fill(80), 300, 100, options);
      const covered = ctx.lineTo.mock.calls.filter(([x, y]) => x < 300 && y === 0).map(([x]) => x);
      expect(Math.max(...covered)).toBe(99);
      expect(options).toMatchObject({ spanHz: 300_000, sampleSpanHz: 100_000, tuneHz: 14_200_000, showTuneIndicator: true });
      expect(parseFloat(target.querySelector<HTMLElement>('.waterfall-content .tune-line')!.style.left)).toBeCloseTo(200 / 3);
    } finally { restore(); }
  });

  it('labels the CENTER axis strip with real frequencies, same format as FIX (MOR-4482)', async () => {
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const centre = [...target.querySelectorAll('.freq-axis .tick')].map(node => node.textContent);
    expect(centre).toEqual(['14.000', '14.025', '14.050', '14.075', '14.100']);
    expect(target.querySelector('.freq-axis')!.textContent).not.toMatch(/[+-]\d+k/);
  });

  it('pairs both zoom legends with the displayed span and click coordinates', async () => {
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync(); await flushWaterfallPaint();
    // CENTER shows real frequencies like FIX (MOR-4482); the in-plot legends keep offsets.
    expect([...target.querySelectorAll('.freq-axis .tick')].map(node => node.textContent)).toEqual(['14.025', '14.037', '14.050', '14.063', '14.075']);
    expect(target.querySelector('.span-left')!.textContent).toBe('-25 kHz');
    expect(target.querySelector('.span-right')!.textContent).toBe('+25 kHz');
    const { spectrum } = prepareGeometry(target); pointer(spectrum, 'pointerdown', 201, 150); pointer(spectrum, 'pointerup', 201, 150);
    expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_063_000, 0);
  });

  it('shows absolute preset endpoints in both legends and uses them for click-to-tune', async () => {
    const { target, restore } = await selectView({ startHz: 14_000_000, endHz: 14_200_000 });
    try {
      expect(target.querySelector('.freq-axis')!.textContent).toContain('14.000');
      expect(target.querySelector('.freq-axis')!.textContent).toContain('14.200');
      expect(target.querySelector('.span-left')!.textContent).toContain('14.000');
      expect(target.querySelector('.span-right')!.textContent).toContain('14.200');
      const { spectrum } = prepareGeometry(target); pointer(spectrum, 'pointerdown', 202, 25); pointer(spectrum, 'pointerup', 202, 25);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledExactlyOnceWith(14_025_000, 0);
    } finally { restore(); }
  });

  it.each(['zoom', 'preset'] as const)('resizes the real filter width in displayed %s coordinates', async (kind) => {
    const geometry = await import('../passband-geometry');
    const actual = await vi.importActual<typeof import('../passband-geometry')>('../passband-geometry');
    const previousWidth = passbandHarness.getFilterWidthFromRightEdgeHz.getMockImplementation()!;
    const previousGeometry = vi.mocked(geometry.getPassbandGeometry).getMockImplementation()!;
    const passband = await vi.importActual<typeof import('$lib/radio/passband')>('$lib/radio/passband');
    passbandHarness.getFilterWidthFromRightEdgeHz.mockImplementation(passband.getFilterWidthFromRightEdgeHz);
    vi.mocked(geometry.getPassbandGeometry).mockImplementation(actual.getPassbandGeometry);
    let restore = noop;
    try {
      let target: HTMLElement;
      if (kind === 'preset') { const selected = await selectView({ startHz: 14_000_000, endHz: 14_200_000 }); target = selected.target; restore = selected.restore; }
      else { target = mountPanel(); emitFrame(); target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync(); await flushWaterfallPaint(); }
      const { waterfall } = prepareGeometry(target);
      const zone = waterfall.querySelector('.passband-resize-zone')!;
      const edge = kind === 'zoom' ? 111 : 52.75;
      pointer(zone, 'pointerdown', 203, edge); pointer(waterfall, 'pointermove', 203, edge); pointer(waterfall, 'pointerup', 203, edge);
      expect(handlerHarness.filter.onFilterWidthCommit).toHaveBeenCalledExactlyOnceWith(2_500, 0, 17);
    } finally {
      restore(); passbandHarness.getFilterWidthFromRightEdgeHz.mockImplementation(previousWidth);
      vi.mocked(geometry.getPassbandGeometry).mockImplementation(previousGeometry);
    }
  });

  it('retires resize capture when the requested View changes before release', async () => {
    const target = mountPanel(); emitFrame(); const { waterfall } = prepareGeometry(target);
    pointer(waterfall.querySelector('.passband-resize-zone')!, 'pointerdown', 204, 110);
    pointer(waterfall, 'pointermove', 204, 120);
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync();
    pointer(waterfall, 'pointerup', 204, 120);
    expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
  });

  it('leaves ordinary clicks free to follow pending, confirmed and recentered frames', async () => {
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint(); const { spectrum } = prepareGeometry(target);
    pointer(spectrum, 'pointerdown', 205, 150); pointer(spectrum, 'pointerup', 205, 150);
    setPendingFrequency(0, 14_075_000); flushSync(); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.centerHz).toBe(14_075_000);
    authorityHarness.state.current = authority({ frequencyHz: 14_075_000 }); refreshSpectrumAuthority(); setPendingFrequency(0, null);
    emitFrame({ startFreq: 14_025_000, endFreq: 14_125_000 }); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.centerHz).toBe(14_075_000);
    authorityHarness.state.current = authority({ frequencyHz: 14_085_000 }); refreshSpectrumAuthority();
    emitFrame({ startFreq: 14_035_000, endFreq: 14_135_000 }); await flushWaterfallPaint();
    expect(spectrumRendererHarness.lastOptions.centerHz).toBe(14_085_000);
  });

  it.each([
    ['zoom', 'pointerup'], ['zoom', 'pointercancel'], ['preset', 'pointerup'], ['preset', 'pointercancel'],
  ] as const)('preserves persistent %s View through drag %s', async (kind, ending) => {
    let restore = noop;
    try {
      let target: HTMLElement;
      if (kind === 'preset') { const selected = await selectView({ startHz: 14_000_000, endHz: 14_200_000 }); target = selected.target; restore = selected.restore; }
      else { target = mountPanel(); emitFrame(); target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync(); await flushWaterfallPaint(); }
      const initial = requested(target); const { spectrum } = prepareGeometry(target);
      pointer(spectrum, 'pointerdown', 206, 100); pointer(spectrum, 'pointermove', 206, 120); pointer(spectrum, ending, 206, 120);
      expect(requested(target)).toEqual(initial);
      expect(handlerHarness.vfo.onFreqChange).toHaveBeenCalledTimes(ending === 'pointerup' ? 2 : 1);
    } finally { restore(); }
  });

  it('retires a live spectrum on empty non-OOR frames and recovers without dropping waterfall history', async () => {
    const target = mountPanel(); emitFrame({ pixels: new Uint8Array([80, 80]) }); await flushWaterfallPaint();
    const waterfall = target.querySelector('.waterfall-content canvas');
    spectrumRendererHarness.render.mockClear();
    emitFrame({ pixels: new Uint8Array(0), outOfRange: false }); await flushWaterfallPaint();
    expect(target.querySelector('.spectrum-area canvas')).toBeNull();
    const hatch = target.querySelector<HTMLElement>('.spectrum-area .scope-hatch[data-reason="no pixels"]');
    expect(hatch).not.toBeNull();
    expect(hatch!.style.left).toBe('0%');
    expect(hatch!.style.width).toBe('100%');
    expect(spectrumRendererHarness.render).not.toHaveBeenCalled();
    expect(target.querySelector('.waterfall-content canvas')).toBe(waterfall);
    emitFrame({ pixels: new Uint8Array([1, 2, 3]) }); await flushWaterfallPaint();
    expect([...spectrumRendererHarness.render.mock.calls.at(-1)![1]]).toEqual([1, 2, 3]);
    expect(target.querySelector('.spectrum-area .scope-hatch[data-reason="no pixels"]')).toBeNull();
    expect(target.querySelector('.spectrum-area canvas')).not.toBeNull();
    expect(target.querySelector('.waterfall-content canvas')).toBe(waterfall);
  });

  it('retires resize capture if a same-edge preset changes the displayed carrier position', async () => {
    const presets = await import('$lib/runtime/scope-presets');
    const spy = vi.spyOn(presets, 'scopePresets').mockReturnValue([{ kind: 'band', label: 'Same edges', view: { startHz: 14_010_000, endHz: 14_110_000 } }]);
    try {
      const target = mountPanel(); emitFrame(); setPendingFrequency(0, 14_060_000); flushSync(); await flushWaterfallPaint();
      const before = spectrumRendererHarness.lastOptions.centerHz; const { waterfall } = prepareGeometry(target);
      pointer(waterfall.querySelector('.passband-resize-zone')!, 'pointerdown', 207, 110);
      pointer(waterfall, 'pointermove', 207, 120);
      target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.click(); flushSync();
      expect(spectrumRendererHarness.lastOptions.centerHz).toBe(before);
      expect(requested(target)).toEqual({ startHz: 14_010_000, endHz: 14_110_000 });
      pointer(waterfall, 'pointerup', 207, 120);
      expect(handlerHarness.filter.onFilterWidthCommit).not.toHaveBeenCalled();
    } finally { spy.mockRestore(); }
  });

  it('mounts the zoom cluster in the spectrum corner and nowhere in the MORE toolbar (MOR-4386)', () => {
    const target = mountPanel(); emitFrame();
    const overlay = target.querySelector('.spectrum-area [data-testid="scope-zoom-overlay"]')!;
    expect(overlay).not.toBeNull();
    expect([...overlay.querySelectorAll('button')].map((b) => b.textContent)).toEqual(['\u2212', '+', 'S', 'B']);
    expect(target.querySelectorAll('[data-testid="scope-zoom-in"]')).toHaveLength(1);
    expect(target.querySelector('[data-testid="scope-preset-select"]')).toBeNull();
  });

  it('S opens the band-plan segment under the VFO and B the whole band; pressing the lit key follows the VFO again (MOR-4386)', async () => {
    const presets = await import('$lib/runtime/scope-presets');
    const spy = vi.spyOn(presets, 'scopePresets').mockReturnValue([
      { kind: 'band', label: '20m', view: { startHz: 14_000_000, endHz: 14_350_000 } },
      { kind: 'cw', label: 'CW', view: { startHz: 14_000_000, endHz: 14_070_000 } },
      { kind: 'phone', label: 'PHONE', view: { startHz: 14_150_000, endHz: 14_350_000 } },
      { kind: 'follow', label: 'Follow VFO', view: { follow: 'vfo', spanHz: 100_000 } },
    ]);
    authorityHarness.state.current = authority({ frequencyHz: 14_200_000 });
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view;
    const segment = target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-segment"]')!;
    const band = target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!;
    expect(segment.dataset.segmentKind).toBe('phone');
    segment.click(); flushSync(); await flushWaterfallPaint();
    expect(read()).toEqual({ startHz: 14_150_000, endHz: 14_350_000 });
    expect(segment.getAttribute('aria-pressed')).toBe('true');
    band.click(); flushSync(); await flushWaterfallPaint();
    expect(read()).toEqual({ startHz: 14_000_000, endHz: 14_350_000 });
    expect(band.getAttribute('aria-pressed')).toBe('true');
    expect(segment.getAttribute('aria-pressed')).toBe('false');
    band.click(); flushSync(); await flushWaterfallPaint();
    expect(read().follow).toBe('vfo');
    expect(band.getAttribute('aria-pressed')).toBe('false');
    band.click(); flushSync(); await flushWaterfallPaint();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-in"]')!.click(); flushSync(); await flushWaterfallPaint();
    expect(read()).toEqual({ follow: 'vfo', spanHz: 175_000 });
    spy.mockRestore();
  });

  it('returns a pinned S/B view to following the VFO when the radio leaves its fixed window (CTR) (MOR-4386)', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_200_000, scopeControls: testScopeControls(1) });
    runtimeHarness.state.currentCaps = structuredClone(IC7300_CAPABILITIES);
    const target = mountPanel(); emitFrame({ mode: 1 }); await flushWaterfallPaint();
    const read = () => JSON.parse(target.querySelector('.spectrum-panel')!.getAttribute('data-scope-subscription')!).view;
    target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.click(); flushSync(); await flushWaterfallPaint();
    expect(read()).toEqual({ startHz: 14_000_000, endHz: 14_350_000 });
    // The radio leaves FIX: the OBSERVED readback now says CTR (the frame
    // mode alone is only the fallback — see the MOR-4214 doctrine above).
    authorityHarness.state.current = authority({ frequencyHz: 14_200_000, scopeControls: testScopeControls(0) });
    refreshSpectrumAuthority(); flushSync(); await flushWaterfallPaint();
    expect(read().follow).toBe('vfo');
  });

  it('disables S outside every segment and both keys without freqRanges (MOR-4386)', async () => {
    authorityHarness.state.current = authority({ frequencyHz: 14_200_000 });
    runtimeHarness.state.currentCaps = { ...structuredClone(IC7300_CAPABILITIES), freqRanges: [] };
    const target = mountPanel(); emitFrame(); await flushWaterfallPaint();
    expect(target.querySelector('[data-testid="scope-zoom-overlay"]')).not.toBeNull();
    expect(target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-segment"]')!.disabled).toBe(true);
    expect(target.querySelector<HTMLButtonElement>('[data-testid="scope-zoom-band"]')!.disabled).toBe(true);
  });

});

// MOR-4383: the MAIN→SUB waterfall freeze. Hub sequences are per receiver
// while radio wire epochs stay 0, so after MAIN reaches seq 1000 a SUB frame
// at seq 20 is a NEW row — never a replay. Both tests below run the real
// delivery path: wire bytes → fake WS channel → real ScopeController →
// SpectrumPanel → renderer uploads.
describe('SpectrumPanel waterfall stream identity (MOR-4383)', () => {
  /** Capture every WebGL fixture the canvases create so uploads stay readable. */
  function captureWaterfallFixtures(): {
    uploads: () => number; lastGroupBytes: () => number[][]; restore: () => void;
  } {
    const created: ReturnType<typeof webglFixture>[] = [];
    const previous = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = vi.fn(function (this: HTMLCanvasElement, type: string) {
      if (type === 'webgl2') {
        const fixture = webglFixture(this.width, this.height);
        created.push(fixture);
        return fixture.gl;
      }
      return (previous as (...args: unknown[]) => unknown).call(this, type);
    }) as unknown as typeof HTMLCanvasElement.prototype.getContext;
    const calls = () => created.flatMap((fixture) => fixture.named('texSubImage2D'));
    return {
      uploads: () => calls().length,
      // One pushRow writes one 3-row blended group; the rowUpload buffer is
      // reused, so snapshot the bytes synchronously before the next frame.
      lastGroupBytes: () => calls().slice(-3).map((call) => {
        const src = call.args[8] as Uint8Array;
        const offset = call.args[9] as number;
        return Array.from(src.subarray(offset, offset + (call.args[4] as number)));
      }),
      restore: () => { HTMLCanvasElement.prototype.getContext = previous; },
    };
  }

  it('keeps scrolling rows across a MAIN→SUB switch with a restarted counter', async () => {
    const capture = captureWaterfallFixtures();
    try {
      authorityHarness.state.current = authority({ receiver: 0 });
      const target = mountPanel();
      expect(target.querySelector('.waterfall-content')).not.toBeNull();
      const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
      try {
        emitFrame({ receiver: 0, sequence: 1000 });
        await flushWaterfallPaint();
        expect(push).toHaveBeenCalled();
        const painted = capture.uploads();
        expect(painted).toBeGreaterThan(0);
        // SUB runs its own per-receiver counter: lower seqs on the new
        // receiver are NEW rows, not replays of MAIN's history.
        authorityHarness.state.current = authority({ receiver: 1 });
        refreshSpectrumAuthority(); flushSync();
        emitFrame({ receiver: 1, sequence: 20 });
        await flushWaterfallPaint();
        emitFrame({ receiver: 1, sequence: 21 });
        await flushWaterfallPaint();
        expect(capture.uploads()).toBeGreaterThan(painted);
        expect(push.mock.calls.at(-1)?.[1]).toMatchObject({ slot: 'radio:1', seq: 21 });
      } finally {
        push.mockRestore();
      }
    } finally {
      capture.restore();
    }
  });

  it('SMTH toggles the temporal smoothing of subsequently rendered rows', async () => {
    const capture = captureWaterfallFixtures();
    try {
      const target = mountPanel();
      const update = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
      try {
        const pixels = (value: number): Uint8Array => new Uint8Array(475).fill(value);
        emitFrame({ pixels: pixels(0), sequence: 1 });
        await flushWaterfallPaint();
        emitFrame({ pixels: pixels(20), sequence: 2 });
        await flushWaterfallPaint();
        expect(capture.uploads()).toBeGreaterThan(0);
        // IIR at alpha 0.5: state 10, blended
        // against the previous all-zero row as 1/3, 2/3, 1. The step of 20
        // stays under the level snap (24 steps), which would reseed the smoothing.
        const solid = (value: number): number[] => new Array(475).fill(value);
        expect(capture.lastGroupBytes()).toEqual([solid(3), solid(7), solid(10)]);
        expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ temporalSmoothing: true });
        // The panel toolbar carries the SMTH key bound to enableSmooth.
        const smth = [...target.querySelectorAll('button')]
          .find((button) => button.textContent?.trim() === 'SMTH');
        expect(smth).toBeDefined();
        smth!.click(); flushSync();
        emitFrame({ pixels: pixels(20), sequence: 3 });
        await flushWaterfallPaint();
        // Disabling smoothing reaches the renderer through the enableSmooth
        // → temporalSmoothing binding: raw 20s, blended against the
        // previous smoothed row (all 10) as 13, 17, 20 — never the
        // smoothed 3, 7, 10 above.
        expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ temporalSmoothing: false });
        expect(capture.lastGroupBytes()).toEqual([solid(13), solid(17), solid(20)]);
      } finally {
        update.mockRestore();
      }
    } finally {
      capture.restore();
    }
  });

  it('keeps the AUTO choice when the panel is rebuilt', async () => {
    const capture = captureWaterfallFixtures();
    try {
      const first = mountPanel();
      first.querySelector<HTMLButtonElement>('[data-testid="scope-auto-floor-toggle"]')!.click();
      flushSync();
      expect(first.querySelector('[data-testid="scope-auto-floor-toggle"]')!.getAttribute('aria-pressed')).toBe('false');
      expect(localStorage.getItem('rigplane-auto-floor')).toBe('off');
      // A workspace import rebuilds the panel: the old instance goes away and a fresh one starts from the saved choice, not from the default.
      await unmount(components.pop()!); flushSync();
      first.remove();
      const rebuilt = mountPanel();
      emitFrame({ sequence: 1 });
      await flushWaterfallPaint();
      expect(rebuilt.querySelector('[data-testid="scope-auto-floor-toggle"]')!.getAttribute('aria-pressed')).toBe('false');
      expect(spectrumRendererHarness.lastOptions).toMatchObject({ adaptiveLevels: false });
    } finally {
      capture.restore();
    }
  });

  it('replaces a saved OFF choice when AUTO is switched back on', () => {
    localStorage.setItem('rigplane-auto-floor', 'off');
    const target = mountPanel();
    const auto = target.querySelector<HTMLButtonElement>('[data-testid="scope-auto-floor-toggle"]')!;
    expect(auto.getAttribute('aria-pressed')).toBe('false');
    auto.click();
    flushSync();
    expect(auto.getAttribute('aria-pressed')).toBe('true');
    expect(localStorage.getItem('rigplane-auto-floor')).toBe('on');
  });

  it('keeps the AUTO toggle working when the browser refuses to save the choice', () => {
    const save = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('full', 'QuotaExceededError'); });
    try {
      const target = mountPanel();
      const auto = target.querySelector<HTMLButtonElement>('[data-testid="scope-auto-floor-toggle"]')!;
      auto.click();
      flushSync();
      expect(auto.getAttribute('aria-pressed')).toBe('false');
    } finally {
      save.mockRestore();
    }
  });

  it('does not save anything until the user changes the AUTO choice', () => {
    mountPanel();
    expect(localStorage.getItem('rigplane-auto-floor')).toBeNull();
  });

  it('returns to fixed mapping when the visible AUTO toggle is switched off', async () => {
    const capture = captureWaterfallFixtures();
    try {
      const target = mountPanel();
      const update = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
      try {
        emitFrame({ sequence: 1 });
        await flushWaterfallPaint();
        expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ autoFloor: true, refLevel: 0 });
        expect(spectrumRendererHarness.lastOptions).toMatchObject({ adaptiveLevels: true, refLevel: 0 });
        const auto = target.querySelector<HTMLButtonElement>('[data-testid="scope-auto-floor-toggle"]');
        expect(auto).not.toBeNull();
        expect(auto!.getAttribute('aria-pressed')).toBe('true');
        auto!.click();
        flushSync();
        emitFrame({ sequence: 2 });
        await flushWaterfallPaint();
        expect(auto!.getAttribute('aria-pressed')).toBe('false');
        expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ autoFloor: false, refLevel: 0 });
        expect(spectrumRendererHarness.lastOptions).toMatchObject({ adaptiveLevels: false, refLevel: 0 });
      } finally {
        update.mockRestore();
      }
    } finally {
      capture.restore();
    }
  });

  it.each([
    [{ hideToolbar: true }, true], [{ hideScopeControls: true }, true],
    [{ hideToolbar: true, autoFloor: false }, false], [{ hideScopeControls: true, autoFloor: false }, false],
  ])('without AUTO controls (%j) adaptive mapping is %s: the user\'s AUTO choice holds', async (props, adaptive) => {
    const update = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
    try {
      const target = mountPanel(props);
      emitFrame({ sequence: 1 });
      await flushWaterfallPaint();
      expect(target.querySelector('[data-testid="scope-auto-floor-toggle"]')).toBeNull();
      expect(requestWaterfallRefStep(1)).toBe(false);
      expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ autoFloor: adaptive, refLevel: 0 });
    } finally {
      update.mockRestore();
    }
  });

  it('AUTO on: the real REF keys step the waterfall offset, never the radio REF (MOR-4605)', async () => {
    const capture = captureWaterfallFixtures();
    try {
      const target = mountPanel();
      const update = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
      try {
        emitFrame({ sequence: 1 });
        await flushWaterfallPaint();
        const auto = target.querySelector<HTMLButtonElement>('[data-testid="scope-auto-floor-toggle"]')!;
        // The desktop waterfall offset cluster of the panel's own toolbar.
        const refGroup = Array.from(target.querySelectorAll<HTMLElement>('.toolbar-group.hide-mobile'))
          .find((item) => item.querySelector('.toolbar-label')?.textContent?.trim() === enUS['core.scope.more.waterfallOffset'])!;
        const refButtons = Array.from(refGroup.querySelectorAll<HTMLButtonElement>('button'));
        // No radio REF intent was dispatched while stepping the offset
        // (SpectrumToolbar.component.test.ts pins the dispatch side).
        refButtons[1]!.click();
        flushSync();
        expect(refGroup.querySelector('.toolbar-value')!.textContent).toBe('+5');
        emitFrame({ sequence: 2 });
        await flushWaterfallPaint();
        expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ autoFloor: true, refLevel: 5 });
        expect(spectrumRendererHarness.lastOptions).toMatchObject({ adaptiveLevels: true, refLevel: 5 });
        // BRT keeps shifting the waterfall on top of the REF offset.
        const brtGroup = Array.from(target.querySelectorAll<HTMLElement>('.toolbar-group.hide-mobile'))
          .find((item) => item.querySelector('.toolbar-label')?.textContent?.trim() === 'BRT')!;
        Array.from(brtGroup.querySelectorAll<HTMLButtonElement>('button'))[0]!.click();
        flushSync();
        emitFrame({ sequence: 3 });
        await flushWaterfallPaint();
        expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ autoFloor: true, refLevel: 0 });
        // AUTO off: the waterfall returns to the pure BRT scale and the
        // offset stops applying.
        auto.click();
        flushSync();
        expect(refGroup.querySelector('.toolbar-label')?.textContent?.trim()).toBe('REF');
        emitFrame({ sequence: 4 });
        await flushWaterfallPaint();
        expect(update.mock.calls.at(-1)?.[0]).toMatchObject({ autoFloor: false, refLevel: -5 });
        expect(spectrumRendererHarness.lastOptions).toMatchObject({ adaptiveLevels: false, refLevel: -5 });
      } finally {
        update.mockRestore();
      }
    } finally {
      capture.restore();
    }
  });
});

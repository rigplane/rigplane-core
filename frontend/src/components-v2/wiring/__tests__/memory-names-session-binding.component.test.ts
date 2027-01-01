/**
 * MOR-6666 — channel names belong to the control session that read them.
 *
 * The unit suite (`tuning-source.test.ts`) hands `publishMemoryNames` and
 * `memoryChannelTag` their identifiers by hand, so it passes even when the
 * screen wires the wrong epoch or a read-only screen wipes the names with
 * an empty publish. This file mounts the real `SemanticRadioSurfaces` and
 * drives the whole chain — book read, publish effect, view-model tag, glass:
 *
 *   1. station A (epoch 10) reads a named channel; the glass shows its name;
 *   2. station B connects with the SAME providerGeneration, group and
 *      channel number but a new epoch and a nameless entry: the old name
 *      must not appear on the glass;
 *   3. a read-only screen mounted over published names never publishes, so
 *      the names survive it (no empty-list overwrite);
 *   4. a name read by the Memory window reaches an already open read-only
 *      glass, with no remount and no new radio snapshot.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, unmount } from 'svelte';
import type { Capabilities } from '$lib/types/capabilities';
import type { ControlSessionSnapshot } from '$lib/runtime/frontend-runtime';
import type { ReceiverState, ServerState } from '$lib/types/state';
import type { MemoryPageDto } from '$lib/types/memory-list';
import type { ScopeStream } from '$lib/runtime/scope-stream';
import type { RadioViewModel } from '../../../semantic/radio-view-model';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import {
  knownMemoryName, publishMemoryNames,
} from '$lib/runtime/memory-names.svelte';

let txHarness: ManagedAppTxHarness;

const h = vi.hoisted(() => ({
  state: null as ServerState | null,
  caps: null as Capabilities | null,
  session: { state: 'disconnected', epoch: -1 } as ControlSessionSnapshot,
  sessionSubscriber: undefined as ((next: ControlSessionSnapshot) => void) | undefined,
  audio: { rxEnabled: false, txEnabled: true, volume: 50, muted: false },
  api: null as unknown,
  notify: () => {},
}));

/** One shared runtime object for both runtime specifiers (mirrors the
 *  semantic-lcd-migration harness): the book reads pages through the real
 *  HTTP client, which the tests steer with a stubbed global `fetch`. */
vi.mock('$lib/runtime/frontend-runtime', async () => {
  const { fetchMemoryPage } = await import('$lib/transport/http-client');
  const { createSubscriber } = await import('svelte/reactivity');
  let update = () => {};
  const subscribe = createSubscriber((notify) => { update = notify; return () => {}; });
  h.notify = () => update();
  h.api ??= {
    fetchMemoryPage,
    get state() { subscribe(); return h.state; },
    get caps() { subscribe(); return h.caps; },
    get controlSession() { return h.session; },
    subscribeControlSession(handler: (next: ControlSessionSnapshot) => void) {
      h.sessionSubscriber = handler;
      return () => { if (h.sessionSubscriber === handler) h.sessionSubscriber = undefined; };
    },
    subscribeControlAuthority(handler: (publication: {
      state: unknown; caps: unknown; session: unknown;
      rxAudioTarget: { muted: boolean; rxEnabled: boolean };
    }) => void) {
      handler({
        state: h.state, caps: h.caps, session: h.session,
        rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
      });
      return () => {};
    },
    connectionStatus: 'disconnected',
    pttStyle: 'latch',
    radioPowerOn: null,
    connection: { status: 'disconnected', radioPowerOn: null },
    get audio() { return h.audio; },
    connectionAudio: false,
    defaultScopeStatus: {
      source: null, available: false, resourceSelected: false, demand: 0,
      lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
    },
    get scope() {
      return {
        registerPresentationDriver: vi.fn(),
        stream: vi.fn(() => null),
        setFrameAuthority: vi.fn(),
        snapshotHealth: vi.fn(() => ({ demanded: false, transport: 'disconnected', frameSeen: false })),
        hardwareScopeConnected: false,
      };
    },
    onTxAudioDied: () => () => {},
    bootstrap: async () => () => {},
  };
  return {
    runtime: h.api,
    presentationResources: { acquire: vi.fn(() => ({})), release: vi.fn() },
  };
});

vi.mock('../../../lib/local-extensions/LocalExtensionsHost.svelte', async () => {
  const stub = await import('../../layout/__tests__/SpectrumPanelStub.svelte');
  return { default: stub.default };
});
vi.mock('$lib/stores/tuning.svelte', () => ({ applyModeDefault: vi.fn() }));
vi.mock('$lib/stores/connection.svelte', () => ({
  isLiveRadioAvailable: vi.fn(() => true),
  getConnectionStatus: vi.fn(() => ({ connected: false })),
  getWsConnected: vi.fn(() => false),
  hasEverConnected: vi.fn(() => false),
  isStale: vi.fn(() => false),
  getRadioPowerOn: vi.fn(() => null),
  getRadioStatus: vi.fn(() => 'disconnected'),
  getRadioLinkState: vi.fn(() => 'disconnected'),
  isScopeConnected: vi.fn(() => false),
  isAudioConnected: vi.fn(() => false),
  getRigConnected: vi.fn(() => false),
  getRadioReady: vi.fn(() => false),
  getRadioHealth: vi.fn(() => null),
  markScopeFrame: vi.fn(),
}));
vi.mock('$lib/runtime', async () => ({
  runtime: (await import('$lib/runtime/frontend-runtime')).runtime,
  presentationResources: (await import('$lib/runtime/frontend-runtime')).presentationResources,
}));
vi.mock('$lib/runtime/tx-controller/managed-app-host', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/tx-controller/managed-app-host')>();
  return {
    ...actual,
    getManagedAppTxController: () => txHarness.controller,
  };
});
vi.mock('$lib/transport/ws-client', () => ({
  sendCommand: vi.fn(() => true),
  getControlSession: () => ({ ...h.session }),
  onCommandDelivery: () => () => {},
  onControlSessionTransition: () => () => {},
  emitLocalNotification: () => {},
}));
vi.mock('$lib/audio/audio-manager', () => ({
  audioManager: {
    setAudioConfig: vi.fn(),
    startRx: vi.fn(),
    stopRx: vi.fn(),
    setRxVolume: vi.fn(),
    rxEnabled: false,
  },
}));
vi.mock('$lib/stores/capabilities.svelte', () => ({
  capabilitiesMatchGeneration: vi.fn(() => true),
  hasTx: vi.fn(() => true),
  hasDualReceiver: vi.fn(() => false),
  hasAudio: vi.fn(() => false),
  hasSpectrum: vi.fn(() => false),
  hasAnyScope: vi.fn(() => false),
  isAudioFftScope: vi.fn(() => false),
  hasAudioFft: vi.fn(() => false),
  getScopeSource: vi.fn(() => null),
  hasCapability: vi.fn(() => false),
  vfoLabel: vi.fn((slot: 'A' | 'B') => (slot === 'A' ? 'MAIN' : 'SUB')),
  receiverLabel: vi.fn((id: 'MAIN' | 'SUB') => id),
  getCapabilities: vi.fn(() => h.caps),
  setCapabilities: vi.fn(),
  getAgcModes: vi.fn(() => [0, 1, 2, 3]),
  getAgcLabels: vi.fn(() => ({ 0: 'OFF', 1: 'FAST', 2: 'MID', 3: 'SLOW' })),
  getSupportedModes: vi.fn(() => ['USB', 'LSB']),
  getSupportedFilters: vi.fn(() => ['FIL1']),
  getAttValues: vi.fn(() => [0]),
  getAttLabels: vi.fn(() => ({ 0: '0dB' })),
  getPreValues: vi.fn(() => [0]),
  getPreLabels: vi.fn(() => ({ 0: 'OFF' })),
  getKeyboardConfig: vi.fn(() => null),
  getVfoScheme: vi.fn(() => 'main_sub'),
  getAntennaCount: vi.fn(() => 1),
  getSmeterCalibration: vi.fn(() => null),
  getSmeterRedline: vi.fn(() => null),
  getMeterCalibration: vi.fn(() => null),
  getMeterRedline: vi.fn(() => null),
  getControlRange: vi.fn(() => ({ min: 0, max: 255 })),
}));

import SemanticRadioSurfaces from '../SemanticRadioSurfaces.svelte';
import ReadonlyMemoryTagGlassFixture from './fixtures/ReadonlyMemoryTagGlassFixture.svelte';
import {
  closeMemoryWindow, openMemoryWindow,
} from '$lib/runtime/memory-window-state.svelte';

const GROUP = 12;
const CHANNEL = 4;
const GENERATION = 1;
const EPOCH_A = 10;
const EPOCH_B = 11;

const receiver = (freqHz: number): ReceiverState => ({
  freqHz, mode: 'USB', filter: 1, dataMode: 0,
  att: 0, preamp: 0, nb: false, nr: false, afLevel: 128, rfGain: 255,
  squelch: 0, sMeter: 0, agc: 2,
});

/** MAIN recalls group 12 / channel 4; the radio itself reports no memory mode. */
function recallState(): ServerState {
  return {
    revision: 1, stateRevision: 1, freshnessRevision: 1, observationSeq: 1,
    providerGeneration: GENERATION,
    updatedAt: '2026-01-01T00:00:00Z',
    active: 'MAIN', split: false, dualWatch: false, ptt: false,
    tunerStatus: null,
    lastCommandedSource: 'memory', lastRecalledGroup: GROUP, lastRecalledChannel: CHANNEL,
    connection: { rigConnected: true, radioReady: true, controlConnected: true },
    txTarget: { status: 'known', receiver: 'MAIN', slot: null, frequencyHz: 14_250_000 },
    main: receiver(14_250_000), sub: receiver(14_300_000),
    fieldStatus: {
      active: { storePath: 'active', observed: true, freshness: 'fresh', availability: 'available' },
    },
  } as unknown as ServerState;
}

function memoryCaps(): Capabilities {
  return {
    model: 'fixture', scope: false, audio: false, tx: true, stateContractVersion: 1,
    providerGeneration: GENERATION,
    capabilities: ['memory_read'],
    receivers: 2, vfoScheme: 'main_sub', freqRanges: [],
    modes: ['USB', 'LSB'], filters: ['FIL1'],
    memory: {
      addressing: 'group_channel', firstGroup: GROUP, lastGroup: GROUP,
      firstChannel: CHANNEL, lastChannel: CHANNEL, recall: true,
    },
    audioConfig: { sampleRate: 48000, channels: 1, codecs: ['pcm16'] },
    webrtc: { available: false, enabled: false },
    txBands: [], scopeSource: null, audioFftAvailable: false,
  } as unknown as Capabilities;
}

/**
 * The server answers according to the connected station: epoch 10 serves
 * the named channel, epoch 11 the same address with no name. One group,
 * one channel, so a single page completes the read either way.
 */
function stubStationPages(): void {
  vi.stubGlobal('fetch', vi.fn(async () => {
    const named = h.session.epoch === EPOCH_A;
    const page: MemoryPageDto = {
      addressing: 'group_channel', group: GROUP,
      groups: { first: GROUP, last: GROUP },
      channels: { first: CHANNEL, last: CHANNEL },
      recall: true,
      entries: [{
        group: GROUP, channel: CHANNEL, empty: false, status: 'stored',
        ...(named ? { name: 'Harbour Net' } : {}),
        frequencyHz: 14_250_000, mode: 'USB',
      }],
    };
    return { ok: true, status: 200, json: async () => page } as Response;
  }));
}

let target: HTMLDivElement;
let components: ReturnType<typeof mount>[] = [];

function renderSurfaces(props: Record<string, unknown> = {}): void {
  target = document.createElement('div');
  document.body.appendChild(target);
  components.push(mount(SemanticRadioSurfaces, { target, props }));
  flushSync();
}

function glassTag(): string | null {
  return target.querySelector('[data-memory-tag]')?.textContent?.trim() ?? null;
}

async function untilSettled(check: () => boolean, what: string): Promise<void> {
  for (let turn = 0; turn < 1_000; turn++) {
    await Promise.resolve();
    flushSync();
    if (check()) return;
  }
  expect(check(), `${what} (1_000 microtask turns)`).toBe(true);
}

function connect(epoch: number): void {
  h.session = { state: 'connected', epoch };
  h.sessionSubscriber?.(h.session);
  h.notify();
  flushSync();
}

beforeEach(() => {
  txHarness = new ManagedAppTxHarness();
  components = [];
  target = document.createElement('div');
  publishMemoryNames([], null, null);
  flushSync(closeMemoryWindow);
  stubStationPages();
  h.state = recallState();
  h.caps = memoryCaps();
  h.session = { state: 'disconnected', epoch: -1 };
  h.sessionSubscriber = undefined;
  vi.stubGlobal('ResizeObserver', class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  vi.stubGlobal('requestAnimationFrame', () => 0);
  vi.stubGlobal('cancelAnimationFrame', () => {});
});

afterEach(async () => {
  for (const component of components.splice(0)) await unmount(component);
  publishMemoryNames([], null, null);
  flushSync(closeMemoryWindow);
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});

describe('memory names follow the control session (MOR-6666)', () => {
  it('shows the named channel on its station, then drops the name on a new session with the same generation', async () => {
    // Station A reads group 12 / channel 4 "Harbour Net".
    connect(EPOCH_A);
    renderSurfaces();
    flushSync(openMemoryWindow);
    await untilSettled(
      () => glassTag() === 'MEM 4 · Harbour Net',
      'station A names the recalled channel on the glass',
    );

    // Station B connects with the same providerGeneration, group and
    // channel, but a new control-session epoch and a nameless entry. The
    // book is keyed on the session, so it re-reads; the publish effect
    // re-keys the names with it. A screen that passed the wrong epoch
    // would keep answering from A's book here.
    h.state = recallState();
    h.notify();
    connect(EPOCH_B);
    await untilSettled(
      () => glassTag() === 'MEM 4',
      'station B shows the channel without station A’s name',
    );
    expect(target.textContent).not.toContain('Harbour Net');
  });

  it('a name read by the Memory window reaches an already open read-only display', async () => {
    // The read-only glass opens over the recalled-but-unnamed MEM 4, before
    // the book read completes. The Memory window (interactive mount) then
    // reads the named entry and publishes it. The open glass must gain the
    // name with no remount and no new radio snapshot — a glass that froze
    // at mount (or only follows state deliveries) keeps showing bare MEM 4.
    connect(EPOCH_A);
    const glassTarget = document.createElement('div');
    document.body.appendChild(glassTarget);
    components.push(mount(ReadonlyMemoryTagGlassFixture, { target: glassTarget }));
    flushSync();
    const glassText = () =>
      glassTarget.querySelector('[data-testid="readonly-memory-tag"]')?.textContent ?? '';
    const glassNode = () => glassTarget.querySelector('[data-testid="readonly-memory-tag"]');
    await untilSettled(
      () => glassText().includes('MEM 4'),
      'the open read-only glass shows recalled MEM 4',
    );
    expect(glassText()).not.toContain('Harbour Net');
    const opened = glassNode();
    expect(opened).not.toBeNull();

    const stateBefore = h.state;
    const capsBefore = h.caps;
    renderSurfaces();
    flushSync(openMemoryWindow);
    await untilSettled(
      () => glassText().includes('Harbour Net'),
      'the already open glass gains the name from the Memory window read',
    );
    expect(glassText()).toContain('MEM 4');
    // The same node, updated — not a remount — and the radio never
    // delivered a new snapshot in between.
    expect(glassNode()).toBe(opened);
    expect(h.state).toBe(stateBefore);
    expect(h.caps).toBe(capsBefore);
  });

  it('a read-only screen never publishes, so it cannot wipe the names with an empty list', async () => {
    connect(EPOCH_A);
    renderSurfaces();
    flushSync(openMemoryWindow);
    await untilSettled(
      () => glassTag() === 'MEM 4 · Harbour Net',
      'station A names the recalled channel on the glass',
    );
    for (const component of components.splice(0)) await unmount(component);

    // The read-only glass resolves the same session's names through the
    // real view model, and its mount publishes nothing: without the
    // `readonlyDisplay` guard the effect below would publish this mount's
    // (never read, always empty) book and clear A's names.
    let readonlyView = null as RadioViewModel | null;
    const readonlyDisplay = createRawSnippet<
      [RadioViewModel, ScopeStream | null, ScopeStream | null]
    >((view) => {
      readonlyView = view?.() ?? null;
      return { render: () => '<span></span>' };
    });
    renderSurfaces({ readonlyDisplay });
    flushSync();
    expect(readonlyView?.memoryTag?.text).toBe('MEM 4 · Harbour Net');
    expect(knownMemoryName(GROUP, CHANNEL, GENERATION, EPOCH_A)).toBe('Harbour Net');
  });
});

/**
 * MOR-6575 — a saved display-only segmentline layout (`peer-split`,
 * `unified-instrument`, `panadapter-first`) must not open AUTO in the
 * shipped build: `getLayoutMode(false)` opens the declared manifest
 * fallback (`lcd-cockpit`, via `unified/panadapter -> peer-split`), the
 * stored workspace value is untouched, and the skin production actually
 * mounts for that mode still keys the transmitter.
 *
 * The mount half reuses the proven ManagedAppTxHarness + live-state
 * scaffolding of `semantic-lcd-migration.component.test.ts` (same tree:
 * `LcdCockpitSkin` is a thin wrapper around `LcdLayout variant="cockpit"`),
 * with the REAL layout/workspace stores — no `getLayoutMode` mock, so the
 * preference → fallback → skin chain under test is the production one.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { Capabilities } from '$lib/types/capabilities';
import type { ControlSessionSnapshot } from '$lib/runtime/frontend-runtime';
import type { RxAudioTargetSnapshot } from '$lib/stores/audio.svelte';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';

let txHarness: ManagedAppTxHarness;

const h = vi.hoisted(() => {
  const box = {
    state: null as unknown,
    caps: null as unknown,
    authoritySubscribers: new Set<(next: {
      state: unknown;
      caps: unknown;
      session: ControlSessionSnapshot;
      rxAudioTarget: RxAudioTargetSnapshot;
    }) => void>(),
    audio: { rxEnabled: false, txEnabled: false, volume: 50, muted: false },
    audioFft: false,
    acquired: [] as [string, string][],
    released: [] as unknown[],
    leases: [] as unknown[],
  };
  return {
    ...box,
    presentationResources: {
      acquire(resource: string, consumer: string) {
        h.acquired.push([resource, consumer]);
        const lease = { resource, consumer };
        h.leases.push(lease);
        return lease;
      },
      release(lease: unknown) { h.released.push(lease); },
      configure: vi.fn(),
      snapshot: vi.fn(() => ({ demand: 0, health: 'inactive' })),
    },
    scope: {
      registerPresentationDriver: vi.fn(),
      stream: vi.fn(),
      setFrameAuthority: vi.fn(),
      snapshotHealth: vi.fn(() => ({ demanded: false, transport: 'disconnected', frameSeen: false })),
      hardwareScopeConnected: false,
    },
    runtimePromise: null as Promise<unknown> | null,
    notify: () => {},
    runtime(): Promise<unknown> {
      h.runtimePromise ??= (async () => {
        const { createSubscriber } = await import('svelte/reactivity');
        const { ScopeStream } = await import('$lib/runtime/scope-stream');
        const streams = Object.fromEntries((['hardware', 'audio_fft'] as const).map(source => [source,
          new ScopeStream({ subscribe: () => () => {}, close() {} }, {
            source: source === 'hardware' ? 'radio' : 'audio_fft',
            sourceId: source === 'hardware' ? 'scope' : 'audio-scope', epoch: 0,
          }, 'borrowed')]));
        h.scope.stream.mockImplementation((source: 'hardware' | 'audio_fft') => streams[source]);
        let update = () => {};
        const subscribe = createSubscriber((notify) => { update = notify; return () => {}; });
        h.notify = () => update();
        return {
          get state() { subscribe(); return h.state; },
          get caps() { subscribe(); return h.caps; },
          subscribeControlAuthority(handler: (typeof h.authoritySubscribers extends Set<infer T> ? T : never)) {
            h.authoritySubscribers.add(handler);
            handler({
              state: h.state, caps: h.caps,
              session: { state: 'disconnected', epoch: -1 },
              rxAudioTarget: Object.freeze({
                muted: h.audio.muted,
                rxEnabled: h.audio.rxEnabled,
              }),
            });
            return () => { h.authoritySubscribers.delete(handler); };
          },
          get scope() { return h.scope; },
          connectionStatus: 'disconnected',
          controlSession: Object.freeze({ state: 'disconnected', epoch: -1 }) satisfies ControlSessionSnapshot,
          radioPowerOn: null,
          connection: { status: 'disconnected', radioPowerOn: null },
          get audio() { return h.audio; },
          connectionAudio: false,
          defaultScopeStatus: {
            source: null, available: false, resourceSelected: false, demand: 0,
            lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
          },
          onTxAudioDied: () => () => {},
          bootstrap: async () => () => {},
        };
      })();
      return h.runtimePromise;
    },
  };
});

vi.mock('../../../lib/local-extensions/LocalExtensionsHost.svelte', async () => {
  const stub = await import('./SpectrumPanelStub.svelte');
  return { default: stub.default };
});
// NOTE: `$lib/stores/layout.svelte` is deliberately NOT mocked here — the
// fallback under test lives in the real `getLayoutMode`.
vi.mock('$lib/stores/tuning.svelte', () => ({ applyModeDefault: vi.fn() }));
vi.mock('$lib/stores/lcd-display-mode.svelte', () => ({
  getLcdDisplayMode: vi.fn(() => 'clean'),
  setLcdDisplayMode: vi.fn(),
  LCD_DISPLAY_MODES: ['clean', 'vintage', 'crt', 'flicker'],
}));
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

vi.mock('../../../lib/runtime/frontend-runtime', async () => ({
  runtime: await h.runtime(),
  presentationResources: h.presentationResources,
}));
vi.mock('$lib/runtime/frontend-runtime', async () => ({
  runtime: await h.runtime(),
  presentationResources: h.presentationResources,
}));
vi.mock('$lib/runtime', async () => ({
  runtime: await h.runtime(),
  presentationResources: h.presentationResources,
}));

vi.mock('$lib/runtime/tx-controller/managed-app-host', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/tx-controller/managed-app-host')>();
  return {
    ...actual,
    getManagedAppTxController: () => txHarness.controller,
  };
});

vi.mock('$lib/stores/capabilities.svelte', () => ({
  hasTx: vi.fn(() => true),
  hasDualReceiver: vi.fn(() => true),
  hasAudio: vi.fn(() => false),
  hasSpectrum: vi.fn(() => false),
  hasAnyScope: vi.fn(() => false),
  isAudioFftScope: vi.fn(() => false),
  hasAudioFft: vi.fn(() => h.audioFft),
  getScopeSource: vi.fn(() => null),
  hasCapability: vi.fn(() => false),
  vfoLabel: vi.fn((slot: 'A' | 'B') => (slot === 'A' ? 'MAIN' : 'SUB')),
  receiverLabel: vi.fn((id: 'MAIN' | 'SUB') => id),
  getCapabilities: vi.fn(() => ({ freqRanges: [], modes: [], filters: [] })),
  setCapabilities: vi.fn(),
  getAgcModes: vi.fn(() => [0, 1, 2, 3]),
  getAgcLabels: vi.fn(() => ({ 0: 'OFF', 1: 'FAST', 2: 'MID', 3: 'SLOW' })),
  getSupportedModes: vi.fn(() => ['USB', 'LSB', 'CW', 'AM', 'FM']),
  getSupportedFilters: vi.fn(() => ['FIL1', 'FIL2', 'FIL3']),
  getAttValues: vi.fn(() => [0, 10, 20]),
  getAttLabels: vi.fn(() => ({ 0: '0dB', 1: '10dB', 2: '20dB' })),
  getPreValues: vi.fn(() => [0, 1, 2]),
  getPreLabels: vi.fn(() => ({ 0: 'OFF', 1: 'PRE1', 2: 'PRE2' })),
  getKeyboardConfig: vi.fn(() => null),
  getVfoScheme: vi.fn(() => 'main_sub'),
  getAntennaCount: vi.fn(() => 1),
  getSmeterCalibration: vi.fn(() => null),
  getSmeterRedline: vi.fn(() => null),
  getMeterCalibration: vi.fn(() => null),
  getMeterRedline: vi.fn(() => null),
  getControlRange: vi.fn(() => ({ min: 0, max: 255 })),
}));

import { getLayoutOptions } from '$lib/local-extensions/host-ui';
import { getLayoutMode } from '$lib/stores/layout.svelte';
import { getWorkspace, initWorkspaceStore } from '../../../presentation/workspace/store.svelte';
import { hasCapability } from '$lib/stores/capabilities.svelte';
import { topologyFixtures, type TopologyFixtureId } from '../../../semantic/fixtures/topologies';
import { resolveSkinId } from '../../../skins/registry';
import LcdCockpitSkin from '../../../skins/lcd-cockpit/LcdCockpitSkin.svelte';

const fresh = { storePath: 'x', observed: true, freshness: 'fresh', availability: 'available' };
const receiver = (hz: number) => ({ freqHz: hz, mode: 'USB', filter: 1, dataMode: 0 });

function liveState(mainHz = 14250000): unknown {
  const paths = ['active', 'split', 'dualWatch', 'txTarget'];
  for (const rx of ['main', 'sub']) {
    paths.push(`${rx}.freqHz`, `${rx}.mode`, `${rx}.filter`);
  }
  return {
    active: 'MAIN', split: false, dualWatch: false, ptt: false,
    txTarget: { status: 'known', receiver: 'MAIN', slot: null, frequencyHz: mainHz },
    main: receiver(mainHz), sub: receiver(mainHz + 50000),
    fieldStatus: Object.fromEntries(paths.map((p) => [p, fresh])),
  };
}

function capsFor(id: TopologyFixtureId, extra: readonly string[] = []): Capabilities {
  const scheme = topologyFixtures[id].vfoScheme;
  const dual = scheme === 'ab_shared' || scheme === 'main_sub';
  return {
    model: 'fixture', scope: false, audio: true, tx: true,
    capabilities: [...(dual ? ['audio', 'tx', 'dual_rx'] : ['audio', 'tx']), ...extra],
    receivers: dual ? 2 : 1, vfoScheme: scheme, freqRanges: [], modes: [], filters: [],
    audioConfig: { sampleRate: 48000, channels: 1, codecs: ['pcm16'] },
    webrtc: { available: false, enabled: false },
    txBands: [{ start: 14000000, end: 14350000, name: '20m' }],
    scopeSource: null, audioFftAvailable: false,
  } as unknown as Capabilities;
}

function seedWorkspace(layout: string): void {
  const data = new Map<string, string>();
  data.set('rigplane:workspace', JSON.stringify({ version: 2, layout }));
  data.set('rigplane:workspace-migrated:v1', '1');
  initWorkspaceStore({
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => { data.set(k, v); },
  });
}

let mounted: ReturnType<typeof mount>[] = [];
let target: HTMLElement;

beforeEach(() => {
  txHarness = new ManagedAppTxHarness();
  mounted = [];
  h.state = liveState();
  h.caps = capsFor('2/main_sub');
  h.audioFft = false;
  h.acquired = [];
  h.released = [];
  h.leases = [];
  h.scope.registerPresentationDriver.mockClear();
  h.scope.stream.mockClear();
  vi.mocked(hasCapability).mockReturnValue(false);
  localStorage.removeItem('rigplane:show-hidden-layouts');
  vi.stubGlobal('ResizeObserver', class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  vi.stubGlobal('requestAnimationFrame', () => 0);
  vi.stubGlobal('cancelAnimationFrame', () => {});
  Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1440 });
  Object.defineProperty(window, 'innerHeight', { writable: true, configurable: true, value: 900 });
});

afterEach(() => {
  mounted.forEach((c) => unmount(c));
  expect(h.authoritySubscribers.size).toBe(0);
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});

describe('MOR-6575 — hidden segmentline layouts fall back with TX intact', () => {
  it.each(['peer-split', 'unified-instrument', 'panadapter-first'] as const)(
    'stored %s in the release build resolves to the lcd-cockpit skin and stays stored',
    (stored) => {
      seedWorkspace(stored);

      const mode = getLayoutMode(false);
      expect(mode).toBe('lcd-cockpit');
      expect(getWorkspace().layout).toBe(stored);

      const skin = resolveSkinId({
        capabilities: capsFor('2/main_sub'),
        layoutPreference: mode,
        isMobile: false,
        hasAnyScope: true,
      });
      expect(skin).toBe('lcd-cockpit');
    },
  );

  it('the release menu offers none of the three; the development one keeps them', () => {
    const hidden = ['peer-split', 'unified-instrument', 'panadapter-first'];
    const release = getLayoutOptions(false).map((option) => option.value as string);
    const development = getLayoutOptions(true).map((option) => option.value as string);

    expect(release.filter((value) => hidden.includes(value))).toEqual([]);
    expect(development).toEqual(expect.arrayContaining(hidden));
  });

  it.each(['peer-split', 'unified-instrument', 'panadapter-first'] as const)(
    'the fallback skin mounted for a stored %s keys the transmitter on click',
    (stored) => {
      seedWorkspace(stored);
      const mode = getLayoutMode(false);
      const skin = resolveSkinId({
        capabilities: capsFor('2/main_sub'),
        layoutPreference: mode,
        isMobile: false,
        hasAnyScope: true,
      });
      expect(skin).toBe('lcd-cockpit');

      target = document.createElement('div');
      document.body.appendChild(target);
      mounted.push(mount(LcdCockpitSkin, { target }));
      flushSync();

      const key = target.querySelector<HTMLButtonElement>('[data-testid="rx-tx-key"]');
      expect(key).not.toBeNull();
      expect(key!.getAttribute('aria-label')).toBe('Key transmitter');
      key!.click();
      flushSync();
      expect(txHarness.trace()).toEqual([{ transport: 'http', operation: 'transmit_on' }]);
    },
  );

  it('a one-receiver radio with a stored hidden segmentline layout still opens lcd-cockpit', () => {
    seedWorkspace('unified-instrument');

    expect(getLayoutMode(false)).toBe('lcd-cockpit');
    expect(getWorkspace().layout).toBe('unified-instrument');

    const skin = resolveSkinId({
      capabilities: capsFor('1/ab'),
      layoutPreference: getLayoutMode(false),
      isMobile: false,
      hasAnyScope: false,
    });
    expect(skin).toBe('lcd-cockpit');
  });

  it.each(['sdr-test', 'dual-sdr-face'] as const)(
    'stored %s still reads as auto in the release build',
    (stored) => {
      seedWorkspace(stored);

      expect(getLayoutMode(false)).toBe('auto');
      expect(getWorkspace().layout).toBe(stored);
    },
  );
});

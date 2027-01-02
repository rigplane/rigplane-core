/**
 * MOR-7236 — layouts never drive the tuning step.
 *
 * The per-layout `applyModeDefault(activeMode)` `$effect` (covered here for
 * amber-lcd since MOR-1486) is replaced by the single `TuningStepDriver`
 * mounted in App.svelte. Mounting the LCD layout with a known mode leaves
 * the shared step exactly as the operator left it and sends nothing: mode
 * changes with no driver in the tree cannot move the step.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';

const txHarness = new ManagedAppTxHarness();
import { mount, unmount, flushSync } from 'svelte';

vi.mock('../../../lib/local-extensions/LocalExtensionsHost.svelte', async () => {
  const stub = await import('./SpectrumPanelStub.svelte');
  return { default: stub.default };
});
vi.mock('$lib/stores/layout.svelte', () => ({
  useLcdLayout: vi.fn(() => true),
  getLayoutMode: vi.fn(() => 'lcd-cockpit'),
  cycleLayoutMode: vi.fn(),
  setLayoutMode: vi.fn(),
}));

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

const rt = vi.hoisted(() => ({ state: null as unknown }));

vi.mock('$lib/runtime', () => ({
  runtime: {
    onTxAudioDied: () => () => {},
    get state() { return rt.state; },
    caps: null,
    subscribeControlAuthority(handler: (publication: unknown) => void) {
      handler({
        state: rt.state, caps: null, session: { state: 'disconnected', epoch: 0 },
        rxAudioTarget: Object.freeze({ muted: false, rxEnabled: false }),
      });
      return () => {};
    },
    connectionStatus: 'disconnected',
    radioPowerOn: null,
    connection: { status: 'disconnected', radioPowerOn: null },
    audio: { rxEnabled: false, txEnabled: false, volume: 50, muted: false },
    connectionAudio: false,
    defaultScopeStatus: {
      source: null, available: false, resourceSelected: false, demand: 0,
      lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
    },
    scope: { setFrameAuthority: vi.fn(), hardwareScopeConnected: false, registerPresentationDriver: vi.fn(), subscribe: vi.fn(() => () => {}) },
    bootstrap: vi.fn(async () => vi.fn()),
  },
  presentationResources: {
    acquire: vi.fn(() => ({ resource: 'x', consumer: 'x' })),
    release: vi.fn(),
    configure: vi.fn(),
    snapshot: vi.fn(() => ({ demand: 0, health: 'inactive' })),
  },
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
  getCapabilities: vi.fn(() => ({ freqRanges: [], modes: [], filters: [] })),
  setCapabilities: vi.fn(),
  getAgcModes: vi.fn(() => [0, 1, 2, 3]),
  getAgcLabels: vi.fn(() => ({ 0: 'OFF', 1: 'FAST', 2: 'MID', 3: 'SLOW' })),
  getSupportedModes: vi.fn(() => ['USB', 'LSB', 'CW', 'AM', 'FM']),
  getSupportedFilters: vi.fn(() => ['FIL1', 'FIL2', 'FIL3']),
  getAttValues: vi.fn(() => [0, 10, 20]),
  getAttLabels: vi.fn(() => ({ 0: '0dB', 10: '10dB', 20: '20dB' })),
  getPreValues: vi.fn(() => [0, 1, 2]),
  getPreLabels: vi.fn(() => ({ 0: 'OFF', 1: 'PRE1', 2: 'PRE2' })),
  getKeyboardConfig: vi.fn(() => null),
  getVfoScheme: vi.fn(() => 'ab'),
  getAntennaCount: vi.fn(() => 1),
  getSmeterCalibration: vi.fn(() => null),
  getSmeterRedline: vi.fn(() => null),
  getMeterCalibration: vi.fn(() => null),
  getMeterRedline: vi.fn(() => null),
  getControlRange: vi.fn(() => ({ min: 0, max: 255 })),
}));

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});

vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({ ok: true } as Response)));

import LcdLayout from '../LcdLayout.svelte';
import { getTuningStep, setTuningStep } from '$lib/stores/tuning.svelte';

let components: ReturnType<typeof mount>[] = [];

/**
 * Mounts a FRESH LcdLayout instance. `rt.state` must be set before calling
 * this — a fresh mount forces a genuine initial read of the current
 * `rt.state` value through `$derived`, so different inputs across separate
 * mounts produce genuinely different, assertable behavior.
 */
function mountFresh(variant: 'cockpit' | 'scope' = 'cockpit') {
  const t = document.createElement('div');
  document.body.appendChild(t);
  const component = mount(LcdLayout, { target: t, props: { variant } });
  flushSync();
  components.push(component);
  return t;
}

beforeEach(() => {
  txHarness.reset();
  components = [];
  rt.state = null;
  localStorage.clear();
  (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mockClear();
});

afterEach(() => {
  components.forEach((c) => unmount(c));
  document.body.innerHTML = '';
  rt.state = null;
});

describe('LcdLayout never drives the tuning step (MOR-7236)', () => {
  it('mounting with a known MAIN mode leaves the shared step untouched and sends nothing', () => {
    setTuningStep(5_000);
    (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mockClear();
    rt.state = { active: 'MAIN', main: { mode: 'USB' }, sub: null };
    mountFresh('cockpit');
    expect(getTuningStep()).toBe(5_000);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('mounting with a different MAIN mode on a fresh mount still leaves the step alone', () => {
    setTuningStep(5_000);
    (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mockClear();
    rt.state = { active: 'MAIN', main: { mode: 'CW' }, sub: null };
    mountFresh('cockpit');
    expect(getTuningStep()).toBe(5_000);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('mounting with SUB active leaves the step alone (scope variant)', () => {
    setTuningStep(5_000);
    (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mockClear();
    rt.state = { active: 'SUB', main: { mode: 'USB' }, sub: { mode: 'RTTY' } };
    mountFresh('scope');
    expect(getTuningStep()).toBe(5_000);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('mounting with no known mode leaves the step alone', () => {
    setTuningStep(5_000);
    (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mockClear();
    rt.state = { active: 'MAIN', main: {}, sub: null };
    mountFresh('cockpit');
    expect(getTuningStep()).toBe(5_000);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it.each(['cockpit', 'scope'] as const)('a mode change after mount leaves the step alone (%s)', (variant) => {
    setTuningStep(5_000);
    (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mockClear();
    rt.state = { active: 'MAIN', main: { mode: 'USB' }, sub: null };
    mountFresh(variant);
    expect(getTuningStep()).toBe(5_000);
    rt.state = { active: 'MAIN', main: { mode: 'CW' }, sub: null };
    flushSync();
    expect(getTuningStep()).toBe(5_000);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('still renders .lcd-layout for both variants without throwing', () => {
    rt.state = { active: 'MAIN', main: { mode: 'USB' }, sub: null };
    expect(mountFresh('cockpit').querySelector('.lcd-layout')).not.toBeNull();
    expect(mountFresh('scope').querySelector('.lcd-layout')).not.toBeNull();
  });
});

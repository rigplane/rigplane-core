/**
 * MOR-6666 — Peer Split / Panadapter First keep one set of band / DSP /
 * RX-audio controls.
 *
 * The shared right column presents the semantic surfaces bare whenever the
 * radio's view model carries them, so the LCD shell retires their legacy
 * twins in both sidebars through the same `declared` channel `RadioLayout`
 * uses. The left BANDS panel keeps its broadcast presets (no semantic
 * vocabulary owns them) but must not show a second HAM tab beside the
 * right column's `BandSurface`. The left FILTER/MODE panels stay: the
 * right column's `FilterSurface` only drives the current filter, and the
 * preset editor (inactive-preset widths, restore-defaults) lives in the
 * legacy panel (P1-1).
 *
 * Each test names the mutation it kills: dropping the `declared` wiring in
 * `LcdLayout` revives the legacy panel while the semantic surface stays,
 * and either half below turns red.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { Capabilities } from '$lib/types/capabilities';
import type { ControlSessionSnapshot } from '$lib/runtime/frontend-runtime';
import type { FieldStatus, ReceiverState, ServerState } from '$lib/types/state';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';

let txHarness: ManagedAppTxHarness;

const h = vi.hoisted(() => {
  const box = {
    state: null as ServerState | null,
    caps: null as Capabilities | null,
    session: { state: 'disconnected', epoch: -1 } as ControlSessionSnapshot,
    audio: { rxEnabled: false, txEnabled: false, volume: 50, muted: false },
    audioFft: false,
  };
  return {
    ...box,
    authoritySubscribers: new Set<(next: {
      state: unknown; caps: unknown; session: unknown;
      rxAudioTarget: { muted: boolean; rxEnabled: boolean };
    }) => void>(),
    runtimePromise: null as Promise<unknown> | null,
    notify: () => {},
    runtime(): Promise<unknown> {
      h.runtimePromise ??= (async () => {
        const { createSubscriber } = await import('svelte/reactivity');
        const { ScopeStream } = await import('$lib/runtime/scope-stream');
        const streams = Object.fromEntries((['hardware', 'audio_fft'] as const).map((source) => [source,
          new ScopeStream({ subscribe: () => () => {}, close() {} }, {
            source: source === 'hardware' ? 'radio' : 'audio_fft',
            sourceId: source === 'hardware' ? 'scope' : 'audio-scope', epoch: 0,
          }, 'borrowed')]));
        let update = () => {};
        const subscribe = createSubscriber((notify) => { update = notify; return () => {}; });
        h.notify = () => update();
        return {
          get state() { subscribe(); return h.state; },
          get caps() { subscribe(); return h.caps; },
          subscribeControlAuthority(handler: (next: {
            state: unknown; caps: unknown; session: unknown;
            rxAudioTarget: { muted: boolean; rxEnabled: boolean };
          }) => void) {
            h.authoritySubscribers.add(handler);
            handler({
              state: h.state, caps: h.caps, session: h.session,
              rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
            });
            return () => { h.authoritySubscribers.delete(handler); };
          },
          get scope() {
            return {
              registerPresentationDriver: vi.fn(),
              stream: (source: 'hardware' | 'audio_fft') => streams[source],
              setFrameAuthority: vi.fn(),
              snapshotHealth: vi.fn(() => ({ demanded: false, transport: 'disconnected', frameSeen: false })),
              hardwareScopeConnected: false,
            };
          },
          get controlSession() { return h.session; },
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
vi.mock('$lib/stores/layout.svelte', () => ({
  useLcdLayout: vi.fn(() => true),
  getLayoutMode: vi.fn(() => 'peer-split'),
  cycleLayoutMode: vi.fn(),
  setLayoutMode: vi.fn(),
}));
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
  presentationResources: {
    acquire: () => ({}),
    release: () => {},
    configure: vi.fn(),
    snapshot: vi.fn(() => ({ demand: 0, health: 'inactive' })),
  },
}));
vi.mock('$lib/runtime/frontend-runtime', async () => ({
  runtime: await h.runtime(),
  presentationResources: {
    acquire: () => ({}),
    release: () => {},
    configure: vi.fn(),
    snapshot: vi.fn(() => ({ demand: 0, health: 'inactive' })),
  },
}));
vi.mock('$lib/runtime', async () => ({
  runtime: await h.runtime(),
  presentationResources: {
    acquire: () => ({}),
    release: () => {},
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

vi.mock('$lib/transport/ws-client', () => ({
  sendCommand: vi.fn(() => true),
  getControlSession: () => ({ ...h.session }),
  onCommandDelivery: () => () => {},
  onControlSessionTransition: () => () => {},
  emitLocalNotification: () => {},
}));
vi.mock('$lib/stores/radio.svelte', () => ({
  getRadioState: () => h.state,
  getActiveReceiver: () => {
    const state = h.state;
    return state?.active === 'SUB' ? (state?.sub ?? null) : (state?.main ?? null);
  },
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
  getCapabilities: vi.fn(() => h.caps),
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
  getVfoScheme: vi.fn(() => 'main_sub'),
  getAntennaCount: vi.fn(() => 1),
  getSmeterCalibration: vi.fn(() => null),
  getSmeterRedline: vi.fn(() => null),
  getMeterCalibration: vi.fn(() => null),
  getMeterRedline: vi.fn(() => null),
  getControlRange: vi.fn(() => ({ min: 0, max: 255 })),
}));

import LcdLayout from '../LcdLayout.svelte';
import { hasCapability } from '$lib/stores/capabilities.svelte';

type SegmentlineVariant = 'peer-split' | 'panadapter-first';

const receiver = (freqHz: number): ReceiverState => ({
  freqHz, mode: 'USB', filter: 1, dataMode: 0,
  att: 0, preamp: 0, nb: false, nr: false, afLevel: 128, rfGain: 255,
  squelch: 0, sMeter: 0, agc: 2,
});

function liveState(mainHz = 14250000, providerGeneration = 1): ServerState {
  const paths = ['active', 'split', 'dualWatch', 'txTarget'];
  for (const rx of ['main', 'sub']) {
    paths.push(`${rx}.freqHz`, `${rx}.mode`, `${rx}.filter`);
  }
  return {
    revision: 1, stateRevision: 1, freshnessRevision: 1, observationSeq: 1,
    providerGeneration,
    updatedAt: '2026-01-01T00:00:00Z',
    active: 'MAIN', split: false, dualWatch: false, ptt: false,
    tunerStatus: null,
    connection: { rigConnected: true, radioReady: true, controlConnected: true },
    txTarget: { status: 'known', receiver: 'MAIN', slot: null, frequencyHz: mainHz },
    main: receiver(mainHz), sub: receiver(mainHz + 50000),
    fieldStatus: Object.fromEntries<FieldStatus>(paths.map((path) => [path, {
      storePath: path, observed: true, freshness: 'fresh', availability: 'available',
    }])),
  };
}

/** A radio that carries every twinned group: bands, modes, filters, DSP, audio. */
function richCaps(): Capabilities {
  const band = { name: '20m', start: 14_000_000, end: 14_350_000, default: 14_250_000 };
  return {
    model: 'fixture', scope: false, audio: true, tx: true,
    capabilities: ['audio', 'tx', 'dual_rx', 'split', 'dual_watch', 'nb', 'nr'],
    receivers: 2, vfoScheme: 'main_sub', antennas: 2,
    freqRanges: [{ start: band.start, end: band.end, label: 'HF', bands: [band] }],
    modes: ['USB', 'LSB', 'CW', 'AM', 'FM'], filters: ['FIL1', 'FIL2', 'FIL3'],
    providerGeneration: 1,
    audioConfig: { sampleRate: 48000, channels: 1, codecs: ['pcm16'] },
    webrtc: { available: false, enabled: false },
    txBands: [{ start: 14000000, end: 14350000, name: '20m' }],
    scopeSource: null, audioFftAvailable: false,
  };
}

let mounted: ReturnType<typeof mount>[] = [];
let target: HTMLElement;

function render(variant: SegmentlineVariant): HTMLElement {
  target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(LcdLayout, { target, props: { variant } }));
  flushSync();
  return target;
}

beforeEach(() => {
  txHarness = new ManagedAppTxHarness();
  mounted = [];
  h.state = liveState();
  h.caps = richCaps();
  h.session = { state: 'connected', epoch: 1 };
  h.audioFft = false;
  vi.mocked(hasCapability).mockReturnValue(false);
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

describe('MOR-6666 segmentline single set', () => {
  it.each([
    ['peer-split'],
    ['panadapter-first'],
  ] as const)('the %s right column owns the one HAM control set', (variant) => {
    // MUTATION KILLED: dropping the `declared` wiring in `LcdLayout` — the
    // left BANDS panel shows its legacy HAM tab beside the right column's
    // semantic band surface.
    const t = render(variant);
    expect(t.querySelectorAll('[data-testid="band-surface"]')).toHaveLength(1);
    expect(t.querySelector('.content-right [data-testid="band-surface"]')).not.toBeNull();
    expect(t.querySelector('.content-left [data-testid="band-surface"]')).toBeNull();
    const tabs = [...t.querySelectorAll('.content-left .band-tab')]
      .map((tab) => tab.textContent?.trim());
    expect(tabs).toEqual(['Broadcast']);
  });

  it.each([
    ['peer-split'],
    ['panadapter-first'],
  ] as const)('the %s sidebars keep the filter preset editor but retire their DSP twins', (variant) => {
    // MUTATION KILLED: re-adding `filter` to SEGMENTLINE_DECLARED — the
    // legacy FILTER panel (with the preset editor) vanishes while the right
    // column's FilterSurface only drives the current filter, so the
    // operator loses inactive-preset widths and restore-defaults (P1-1).
    const t = render(variant);
    expect(t.querySelectorAll('[data-testid="filter-surface"]')).toHaveLength(1);
    expect(t.querySelectorAll('[data-testid="dsp-surface"]')).toHaveLength(1);
    for (const panel of ['filter', 'mode']) {
      expect(t.querySelector(`[data-panel-id="${panel}"]`), `legacy ${panel}`).not.toBeNull();
    }
    for (const panel of ['dsp', 'agc']) {
      expect(t.querySelector(`[data-panel-id="${panel}"]`), `legacy ${panel}`).toBeNull();
    }
  });

  it.each([
    ['peer-split'],
    ['panadapter-first'],
  ] as const)('the %s sidebars retire their RX-audio, front-end and scan twins', (variant) => {
    // MUTATION KILLED: retiring only band/filter/DSP — the same bare
    // single-composition path renders RX AUDIO, RF FRONT END and RIT/XIT +
    // SCAN in the right column too, so their sidebar twins must go as well.
    const t = render(variant);
    expect(t.querySelectorAll('[data-testid="rx-audio-surface"]')).toHaveLength(1);
    for (const panel of ['rx-audio', 'rf-front-end', 'rit-xit', 'scan', 'antenna']) {
      expect(t.querySelector(`[data-panel-id="${panel}"]`), `legacy ${panel}`).toBeNull();
    }
  });

  it.each([
    ['peer-split'],
    ['panadapter-first'],
  ] as const)('the %s keeps one Key control and the shared Memory opener', (variant) => {
    // The TX suppression (`hideTxPanel`) and the shared Memory window are
    // untouched by the twin retirement: unkeying stays singular and the
    // opener both sidebars mount still opens the one window.
    const t = render(variant);
    expect(t.querySelector('[data-panel-id="tx"]')).toBeNull();
    expect(t.querySelectorAll('[data-testid="rx-tx-surface"]')).toHaveLength(1);
    expect(t.querySelector('[data-panel-id="memory"]')).not.toBeNull();
  });
});

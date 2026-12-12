/**
 * MOR-1273 — the semantic meters surface wired into `SemanticRadioSurfaces`.
 *
 * The unit tests in `semantic/__tests__/MetersSurface.isolated.test.ts` prove what the
 * surface does with a view model. This file proves the thing only the composed
 * tree can prove: WHERE the meters' TX truth comes from.
 *
 *   (a) MOR-1235 must stay fixed. The whole chain here is real — the shipped
 *       `radio-view-model-adapter`, the real `meters` evidence gate, the real
 *       surface — and only the runtime/authority seams are spies. So the two
 *       decisive experiments are possible: move the raw transmit wire bit and
 *       nothing about the meters may change; move the App TX authority and
 *       everything must.
 *   (b) The default path must stay byte-identical. `SemanticRadioSurfaces`
 *       mounts on sdr-test, both LCD layouts, mobile and the cockpit; a radio
 *       that reports no meters at all must render exactly the element shape it
 *       renders today.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import type { ControlSessionSnapshot } from '$lib/runtime/frontend-runtime';
import type { RxAudioTargetSnapshot } from '$lib/stores/audio.svelte';
import { clearCapabilities, setCapabilities } from '$lib/stores/capabilities.svelte';


const h = vi.hoisted(() => ({
  state: null as unknown,
  caps: null as unknown,
  txController: null as ManagedAppTxController | null,
  session: { state: 'connected', epoch: 1 } as ControlSessionSnapshot,
  sessionSubscriber: null as ((next: ControlSessionSnapshot) => void) | null,
  deferAuthority: false,
  authoritySubscribers: new Set<(next: {
    state: unknown; caps: unknown; session: ControlSessionSnapshot;
    rxAudioTarget: RxAudioTargetSnapshot;
  }) => void>(),
  audio: { muted: true, rxEnabled: false, volume: 0 },
  noop: vi.fn(),
}));

vi.mock('$lib/runtime', () => ({
  runtime: {
    onTxAudioDied: () => () => {},
    get state() { return h.state; },
    get caps() { return h.caps; },
    get controlSession() { return h.session; },
    subscribeControlSession(handler: (next: ControlSessionSnapshot) => void) {
      h.sessionSubscriber = handler;
      return () => { if (h.sessionSubscriber === handler) h.sessionSubscriber = null; };
    },
    subscribeControlAuthority(handler: (typeof h.authoritySubscribers extends Set<infer T> ? T : never)) {
      h.authoritySubscribers.add(handler);
      if (!h.deferAuthority) handler({
        state: h.state, caps: h.caps, session: h.session,
        rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
      });
      return () => { h.authoritySubscribers.delete(handler); };
    },
    // MOR-1279 slice 3B: the wiring now also hands the adapter an
    // App-owned RX-audio snapshot (the FOURTH argument). Muted with no
    // browser stream keeps every fixture below on its pre-1279 path.
    get audio() { return h.audio; },
    get connectionAudio() { return false; },
    // MOR-1312 slice 12B: the wiring now also hands the adapter a
    // scope-display snapshot (the FIFTH argument). Every fixture below
    // declares no scope capability, so this stays on its pre-1312 path
    // regardless of these values.
    get defaultScopeStatus() {
      return {
        source: null, available: false, resourceSelected: false, demand: 0,
        lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
      };
    },
    get radioPowerOn() { return null; },
    get scope() { return { hardwareScopeConnected: false }; },
  },
}));
vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => h.txController,
}));
vi.mock('$lib/runtime/adapters/mod-input-tx-guard.svelte', () => ({
  deriveModInputTxGuardProps: () => ({ visible: false, sourceLabel: null }),
  getModInputTxGuardHandlers: () => ({ onSetLan: vi.fn(), onDismiss: vi.fn() }),
}));
vi.mock('$lib/runtime/commands/panel-commands', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/commands/panel-commands')>();
  return {
    ...actual,
    makeVfoHandlers: () => ({
      onVfoSelect: h.noop, onSplitToggle: h.noop, onDualWatchToggle: h.noop,
    }),
    makeVoxHandlers: () => ({
      onVoxToggle: h.noop, onVoxGainChange: h.noop,
      onAntiVoxGainChange: h.noop, onVoxDelayChange: h.noop,
    }),
    makeTxHandlers: () => ({
      onRfPowerChange: h.noop, onMicGainChange: h.noop, onAtuToggle: h.noop,
      onAtuTune: h.noop, onVoxToggle: h.noop, onCompToggle: h.noop,
      onCompLevelChange: h.noop, onMonToggle: h.noop,
      onMonLevelChange: h.noop, onDriveGainChange: h.noop,
    }),
    // MOR-1279 slice 3B: the RX-audio intent vocabulary.
    makeRxAudioHandlers: () => ({ onMonitorModeChange: h.noop, onAfLevelChange: h.noop }),
    // MOR-1310 slice 9B: the semantic CW-keyer surface's setting intents.
    makeCwPanelHandlers: () => ({
      onKeySpeedChange: h.noop, onCwPitchChange: h.noop, onBreakInDelayChange: h.noop,
      onBreakInModeChange: h.noop, onApfChange: h.noop, onTwinPeakToggle: h.noop,
      onReversePaddleToggle: h.noop,
    }),
    makeAudioRoutingHandlers: () => ({ onFocusChange: h.noop, onSplitStereoChange: h.noop }),
    // MOR-1304 — the wiring now also composes the modeFilter/filterPassband
    // intent vocabulary; `makeModeHandlers` is composed at both call sites
    // (rxAudio's MOD-input remedy and filterIntents), so the stub carries both.
    makeModeHandlers: () => ({
      onModInputChange: h.noop, onModeChange: h.noop, onDataModeChange: h.noop,
    }),
    makeFilterHandlers: () => ({
      onFilterChange: h.noop, onFilterWidthChange: h.noop, onFilterShapeChange: h.noop,
      onIfShiftChange: h.noop, onPbtInnerChange: h.noop, onPbtOuterChange: h.noop,
    }),
    // MOR-1305 — the wiring now also composes the dsp intent vocabulary. This
    // fixture declares no dsp capability or state, so none of these is reachable.
    makeDspHandlers: () => ({
      onNrModeChange: h.noop, onNrLevelChange: h.noop, onNbToggle: h.noop,
      onNbLevelChange: h.noop, onNbDepthChange: h.noop, onNbWidthChange: h.noop,
      onNotchModeChange: h.noop, onNotchFreqChange: h.noop,
      onManualNotchWidthChange: h.noop, onAgcTimeChange: h.noop,
    }),
    makeAgcHandlers: () => ({ onAgcModeChange: h.noop }),
    // MOR-1306 slice 6B: the RF-front-end intent vocabulary.
    makeRfFrontEndHandlers: () => ({
      onAttChange: h.noop, onPreChange: h.noop, onRfGainChange: h.noop,
      onSquelchChange: h.noop, onDigiSelToggle: h.noop, onIpPlusToggle: h.noop,
    }),
    // MOR-1307 slice 7B: the band-select intent the band surface composes.
    makeBandHandlers: () => ({ onBandSelect: h.noop }),
    // MOR-1309 slice 8C: the antenna intent vocabulary.
    makeAntennaHandlers: () => ({ onSelectAnt1: h.noop, onSelectAnt2: h.noop, onToggleRxAnt: h.noop }),
    // MOR-1308 slice 8B: the RIT/XIT and scan intent vocabularies.
    makeRitXitHandlers: () => ({
      onRitToggle: h.noop, onXitToggle: h.noop, onRitOffsetChange: h.noop,
      onXitOffsetChange: h.noop, onClear: h.noop,
    }),
    makeScanHandlers: () => ({
      onScanStart: h.noop, onScanStop: h.noop, onDfSpanChange: h.noop, onResumeChange: h.noop,
    }),
    // MOR-1311 slice 11B: the scope-toolbar/popover intent vocabulary.
    makeScopeControlsHandlers: () => ({
      onModeChange: h.noop, onEdgeChange: h.noop, onSpanChange: h.noop, onSpeedChange: h.noop,
      onHoldChange: h.noop, onRefChange: h.noop, onDualChange: h.noop, onReceiverChange: h.noop,
      onDuringTxChange: h.noop, onCenterTypeChange: h.noop, onVbwChange: h.noop, onRbwChange: h.noop,
    }),
  };
});

import SemanticRadioSurfaces from '../SemanticRadioSurfaces.svelte';
import {
  ManagedAppTxHarness, type ManagedAppTxServerSnapshot,
} from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';


const fresh = {
  storePath: 'x', observed: true, freshness: 'fresh', availability: 'available',
  lastObservedMonotonic: 0,
};
const slot = (freqHz: number) => ({ freqHz, mode: 'USB', filterNum: 1, dataMode: 0 });

/** Every raw meter the MOR-1269 adapter reads, all observed fresh. The
 *  compressor is ON so the txAux-gated COMP tile is reachable. */
const METER_STATE = {
  powerMeter: 120, swrMeter: 30, alcMeter: 40, compMeter: 20,
  vdMeter: 200, idMeter: 90, compressorOn: true, compressorLevel: 40,
} as const;
const METER_PATHS = [
  'powerMeter', 'swrMeter', 'alcMeter', 'compMeter', 'vdMeter', 'idMeter',
  'main.sMeter', 'sub.sMeter', 'compressorOn', 'compressorLevel',
];
const S_METER_CAL = [
  { raw: 0, actual: -54, label: 'S0' },
  { raw: 120, actual: 0, label: 'S9' },
  { raw: 241, actual: 60, label: 'S9+60' },
];

function liveState(withMeters: boolean, over: Partial<ServerState> = {}): ServerState {
  const paths = ['active', 'split', 'dualWatch', 'txTarget'];
  for (const rx of ['main', 'sub']) {
    paths.push(`${rx}.freqHz`, `${rx}.mode`, `${rx}.filter`, `${rx}.activeSlot`);
    for (const v of ['vfoA', 'vfoB']) {
      paths.push(`${rx}.${v}.freqHz`, `${rx}.${v}.mode`, `${rx}.${v}.filterNum`);
    }
  }
  if (withMeters) paths.push(...METER_PATHS);
  const receiver = (hz: number) => ({
    ...slot(hz), vfoA: slot(hz), vfoB: slot(hz + 50000), activeSlot: 'A', filter: 1,
    ...(withMeters ? { sMeter: -12 } : {}),
  });
  return {
    stateContractVersion: 1, providerGeneration: 1,
    active: 'MAIN', split: false, dualWatch: false, ptt: false,
    txTarget: { status: 'known', receiver: 'MAIN', slot: 'A', frequencyHz: 14250000 },
    main: receiver(14250000), sub: receiver(14300000),
    ...(withMeters ? METER_STATE : {}),
    ...over,
    fieldStatus: Object.fromEntries(paths.map((p) => [
      p, p === 'main.sMeter' || p === 'sub.sMeter'
        ? { ...fresh, quality: ['calibrated'] } : fresh,
    ])),
  } as unknown as ServerState;
}

const liveCaps = (withMeters: boolean): Capabilities => ({
  model: 'fixture', scope: false, audio: true, tx: true,
  stateContractVersion: 1, providerGeneration: 1,
  capabilities: withMeters
    ? ['audio', 'tx', 'dual_rx', 'compressor', 'lan_dual_rx_audio_routing']
    : ['audio', 'tx', 'dual_rx', 'lan_dual_rx_audio_routing'],
  receivers: 2, vfoScheme: 'main_sub', freqRanges: [], modes: [], filters: [],
  audioConfig: { sampleRate: 48000, channels: 1, codecs: ['pcm16'] },
  webrtc: { available: false, enabled: false },
  txBands: [{ start: 14000000, end: 14350000, name: '20m' }],
  meterCalibrations: withMeters ? { s_meter: S_METER_CAL } : undefined,
  scopeSource: null, audioFftAvailable: false,
} as unknown as Capabilities);

let target: HTMLDivElement;
let component: ReturnType<typeof mount> | null = null;
let txHarness: ManagedAppTxHarness;

function render(props: { strips?: 'single' | 'dual' } = {}): void {
  target = document.createElement('div');
  document.body.appendChild(target);
  component = mount(SemanticRadioSurfaces, { target, props });
  flushSync();
}

function push(next: ManagedAppTxServerSnapshot): void {
  txHarness.emitServerSnapshot(next);
  for (const subscriber of h.authoritySubscribers) subscriber({
    state: h.state, caps: h.caps, session: h.session,
    rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
  });
  flushSync();
}

function pushSession(next: ControlSessionSnapshot): void {
  h.session = next;
  h.sessionSubscriber?.(next);
  for (const subscriber of h.authoritySubscribers) subscriber({
    state: h.state, caps: h.caps, session: h.session,
    rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
  });
  flushSync();
}

const q = <T extends HTMLElement>(sel: string) => target.querySelector(sel) as T | null;
/** SVG elements have `.dataset` too, but don't satisfy `q`'s `HTMLElement` bound. */
const qSvg = (sel: string) => target.querySelector(sel) as SVGSVGElement | null;
// MOR-2521: S-meter fill rects are permanent nodes; count the lit ones.
const signalFillCount = (): number => [...qSvg('[data-testid="meter-signal"] svg')!
  .querySelectorAll<SVGRectElement>('[data-meter-fill]')]
  .filter((rect) => rect.getAttribute('visibility') !== 'hidden').length;
// MOR-2521: the peak line is a permanent node; shown = visible.
const signalHasPeak = (): boolean => qSvg('[data-testid="meter-signal"] svg')!
  .querySelector('[data-meter-peak]')?.getAttribute('visibility') === 'visible';
const barSvg = (field: string): SVGSVGElement =>
  qSvg(`[data-testid="meter-${field}"] svg`)!;
// MOR-2521: BarGauge fill rects are permanent nodes; count the lit ones.
const barFillCount = (field: string): number =>
  [...barSvg(field).querySelectorAll<SVGRectElement>('[data-gauge-fill]')]
    .filter((rect) => rect.getAttribute('visibility') !== 'hidden').length;
const barPeakX = (field: string): number | null => {
  const x = barSvg(field).querySelector('[data-testid="bar-gauge-peak-marker"]')?.getAttribute('x');
  return x === null || x === undefined ? null : Number(x);
};
const rfState = (): string | undefined => q('[data-testid="meters-surface"]')!.dataset.rfState;
/** `data-meter -> data-relevant` for every rendered tile. */
const relevance = (): Record<string, string> => Object.fromEntries(
  [...target.querySelectorAll<HTMLElement>('[data-meter-tile]')]
    .map((el) => [el.dataset.meter!, el.dataset.relevant!]),
);

beforeEach(() => {
  txHarness = new ManagedAppTxHarness();
  h.txController = txHarness.controller;
  h.state = liveState(true);
  h.caps = liveCaps(true);
  expect(setCapabilities(h.caps as Capabilities)).toBe(true);
  h.session = { state: 'connected', epoch: 1 };
  h.sessionSubscriber = null;
  h.deferAuthority = false;
  h.noop.mockReset();
});

afterEach(() => {
  if (component) unmount(component);
  component = null;
  expect(h.authoritySubscribers.size).toBe(0);
  expect(txHarness.listenerCount()).toBe(0);
  expect(txHarness.trace()).toEqual([]);
  expect(h.sessionSubscriber).toBeNull();
  document.body.innerHTML = '';
  clearCapabilities();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

// ── 1. The structural gate: absent group ⇒ no surface, no element drift ────

describe('the meters surface mounts only when the view model carries the group', () => {
  /**
   * The element shape of the default (single) path, as a LITERAL — the same
   * probe MOR-1265 introduced, re-pinned here.
   *
   * MUTATION KILLED: mounting `MetersSurface` unconditionally (dropping the
   * `{#if view.meters}` structural gate), or wrapping it in a shell every path
   * renders — either changes this sequence for a radio whose MOR-1269 evidence
   * gate declined the group.
   */
  const DEFAULT_PATH_TESTIDS = [
    'vfo-surface', 'vfo-active-receiver', 'vfo-list',
    'vfo-receiver-indicators',
    'vfo-indicator-row', 'receiver-s-meter', 'receiver-s-meter-unknown',
    'vfo-indicator-row', 'receiver-s-meter', 'receiver-s-meter-unknown',
    'vfo-shared-indicators',
    // MOR-1321 (S3a): the VFO ops row and the split RX/TX digest are part of
    // the vfo surface's radio-wide half now, so they belong to the default
    // path's element shape. This fixture's radio is dual-receiver, so the
    // structural gate (more than one VFO) legitimately opens; the single-VFO
    // absence is pinned in `semantic/__tests__/VfoSurface.test.ts`.
    'vfo-ops', 'vfo-split-digest',
    // MOR-1347: this pin is the zone-less direct mount. That path now keeps
    // rx-tx last, after rx-audio.
    // MOR-1279 slice 3B: this fixture's radio DOES have an audio chain
    // (`audio` + `dual_rx`), so the rxAudio surface legitimately mounts here.
    // Its own absent-group gate is pinned in
    // `semantic-rx-audio-wiring.component.test.ts`; what this literal still
    // kills is an UNGATED txAux/meters mount.
    'rx-audio-surface', 'rx-audio-monitor',
    'rx-audio-monitor-local', 'rx-audio-monitor-live', 'rx-audio-monitor-mute',
    'rx-audio-noise-suppression', 'rx-audio-noise-suppression-toggle',
    'rx-audio-af', 'rx-audio-af-value',
    'rx-audio-focus', 'rx-audio-focus-main', 'rx-audio-focus-sub', 'rx-audio-focus-both',
    'rx-audio-focus-value',
    'rx-audio-split', 'rx-audio-split-on', 'rx-audio-split-off', 'rx-audio-split-value',
    'rx-tx-surface', 'rx-tx-state', 'rx-tx-rf-mark', 'rx-tx-rf-label',
    'rx-tx-target', 'rx-tx-key', 'rx-tx-unkey', 'rx-tx-blocked',
  ];
  const testids = () => [...target.querySelectorAll<HTMLElement>('[data-testid]')]
    .map((el) => el.dataset.testid!)
    .filter((id) => id !== 'semantic-radio-surfaces');

  it.each(['single', 'dual'] as const)('renders no meters surface at all without the group (%s)', (strips) => {
    h.state = liveState(false);
    h.caps = liveCaps(false);
    render({ strips });
    expect(q('[data-testid="meters-surface"]')).toBeNull();
    expect(target.innerHTML).not.toContain('data-meter-tile');
  });

  it('leaves the default path element sequence exactly as it is today', () => {
    h.state = liveState(false);
    h.caps = liveCaps(false);
    render();
    expect(testids()).toEqual(DEFAULT_PATH_TESTIDS);
  });

  it.each(['single', 'dual'] as const)('mounts the meters surface when the group is present (%s)', (strips) => {
    render({ strips });
    expect(target.querySelectorAll('[data-testid="meters-surface"]')).toHaveLength(1);
    expect(Object.keys(relevance())).toContain('power');
    expect(q('[data-testid="meter-signal"]')!.dataset.observed).toBe('true');
    expect(q('[data-testid="meter-drainVoltage"]')!.dataset.observed).toBe('true');
  });

  it('keeps one station host across delayed dual-receiver authority', () => {
    h.deferAuthority = true;
    render({ strips: 'dual' });
    expect(h.authoritySubscribers.size).toBe(6);
    expect(() => push({})).not.toThrow();
    expect(target.querySelectorAll('[data-testid="semantic-radio-surfaces"]')).toHaveLength(1);
    expect(target.querySelectorAll('[data-testid="meters-surface"]')).toHaveLength(1);
    expect(h.authoritySubscribers.size).toBe(6);
  });

  it('keeps mounted meter shells but clears readings across a provider generation mismatch', () => {
    h.caps = { ...liveCaps(true), providerGeneration: 2 };
    render();
    expect(q('[data-testid="meters-surface"]')).not.toBeNull();
    expect(q('[data-testid="meter-signal"]')!.dataset.observed).toBe('false');
    expect(q('[data-testid="meter-drainVoltage"]')!.dataset.observed).toBe('false');
  });

  // The S-meter lifecycle, one context boundary per test: the five boundaries
  // in one test re-render the whole surface tree on every push, ~1.1 s on an
  // idle host and several times that on a loaded runner. They do not depend
  // on each other, so each runs from its own mount.
  describe('the mounted S-meter re-seeds immediately across real context boundaries', () => {
    function mountSignalMeter() {
      vi.stubGlobal('matchMedia', (query: string): MediaQueryList => ({
        matches: query === '(prefers-reduced-motion: reduce)', media: query, onchange: null,
        addEventListener: vi.fn(), removeEventListener: vi.fn(),
        addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(() => false),
      }));
      const signalState = (
        active: 'MAIN' | 'SUB', sMeter: number, providerGeneration = 1,
      ): ServerState => {
        const state = liveState(true);
        const key = active === 'MAIN' ? 'main' : 'sub';
        return {
          ...state, active, providerGeneration,
          [key]: { ...state[key], sMeter },
        } as ServerState;
      };
      const setSignal = (
        active: 'MAIN' | 'SUB', sMeter: number, providerGeneration = 1,
      ): void => {
        h.state = signalState(active, sMeter, providerGeneration);
        h.caps = { ...liveCaps(true), providerGeneration };
        expect(setCapabilities(h.caps as Capabilities)).toBe(true);
        push({});
      };
      const signalObserved = (): string | undefined =>
        q('[data-testid="meter-signal"]')!.dataset.observed;
      const armPeak = (active: 'MAIN' | 'SUB', providerGeneration = 1): number => {
        setSignal(active, 40, providerGeneration);
        setSignal(active, -30, providerGeneration);
        expect(signalObserved()).toBe('true');
        expect(signalHasPeak()).toBe(true);
        return signalFillCount();
      };

      h.state = signalState('MAIN', 40);
      render();
      return { setSignal, signalObserved, armPeak };
    }

    it('at a receiver change', () => {
      const { setSignal, signalObserved, armPeak } = mountSignalMeter();
      const receiverFill = armPeak('MAIN');
      setSignal('SUB', -30);
      expect(signalObserved()).toBe('true');
      expect(signalFillCount()).toBe(receiverFill);
      expect(signalHasPeak()).toBe(false);
    });

    it('at a new session epoch', () => {
      const { signalObserved, armPeak } = mountSignalMeter();
      const sessionFill = armPeak('SUB');
      pushSession({ state: 'connected', epoch: 2 });
      expect(signalObserved()).toBe('true');
      expect(signalFillCount()).toBe(sessionFill);
      expect(signalHasPeak()).toBe(false);
    });

    it('at a new provider generation', () => {
      const { setSignal, signalObserved, armPeak } = mountSignalMeter();
      const providerFill = armPeak('SUB');
      setSignal('SUB', -30, 2);
      expect(signalObserved()).toBe('true');
      expect(signalFillCount()).toBe(providerFill);
      expect(signalHasPeak()).toBe(false);
    });

    it('at a disconnect and the reconnect after it', () => {
      const { signalObserved, armPeak } = mountSignalMeter();
      const reconnectFill = armPeak('SUB', 2);
      pushSession({ state: 'disconnected', epoch: 3 });
      expect(signalFillCount()).toBe(0);
      expect(signalHasPeak()).toBe(false);
      pushSession({ state: 'connected', epoch: 4 });
      expect(signalObserved()).toBe('true');
      expect(signalFillCount()).toBe(reconnectFill);
      expect(signalHasPeak()).toBe(false);
    });
  });

  // The radio-wide BarGauge lifecycle, one context boundary per test. Each
  // test mounts the whole surface tree and re-renders it on every push, which
  // costs ~1.4 s for the five boundaries together and 5 s+ on a loaded runner
  // (the single test timed out in quick run 40984435987). The boundaries do
  // not depend on each other, so each runs from its own mount.
  describe('a mounted radio-wide BarGauge across real context boundaries', () => {
    interface PowerGauge {
      setPower(value: number, providerGeneration: number): void;
      armRetainedPeak(epoch: number, providerGeneration: number): void;
    }

    function mountPowerGauge(): PowerGauge {
      vi.useFakeTimers();
      vi.setSystemTime(0);
      vi.stubGlobal('matchMedia', (query: string): MediaQueryList => ({
        matches: false, media: query, onchange: null,
        addEventListener: vi.fn(), removeEventListener: vi.fn(),
        addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(() => false),
      }));
      h.session = { state: 'disconnected', epoch: 0 };
      const initial = liveState(true, { powerMeter: 255 });
      h.state = {
        ...initial,
        fieldStatus: {
          ...initial.fieldStatus,
          powerMeter: { ...fresh, quality: ['calibrated'] },
        },
      };
      // These lifecycle tests need known physics to witness a retained peak:
      // state values are already watts and this synthetic scale supplies only
      // the display-axis maximum. Raw and unknown domains intentionally do not peak.
      h.caps = {
        ...(h.caps as Capabilities),
        meterCalibrations: {
          ...(h.caps as Capabilities).meterCalibrations,
          power: [
            { raw: 0, actual: 0, label: '0' },
            { raw: 255, actual: 255, label: '255' },
          ],
        },
      };
      expect(setCapabilities(h.caps as Capabilities)).toBe(true);
      render();
      push({ intent: 'transmit', observedPtt: 'on' });

      const setPower = (value: number, providerGeneration: number): void => {
        h.state = { ...(h.state as ServerState), powerMeter: value, providerGeneration };
        h.caps = { ...(h.caps as Capabilities), providerGeneration };
        push({ intent: 'transmit', observedPtt: 'on' });
      };
      const armRetainedPeak = (epoch: number, providerGeneration: number): void => {
        setPower(255, providerGeneration);
        pushSession({ state: 'connected', epoch });
        vi.advanceTimersByTime(600);
        flushSync();
        const retainedFill = barFillCount('power');
        expect(retainedFill).toBeGreaterThan(5);
        setPower(25.5, providerGeneration);
        expect(barFillCount('power')).toBe(retainedFill);
        expect(barPeakX('power')).toBeGreaterThan(64);
      };
      return { setPower, armRetainedPeak };
    }

    it('keeps the mounted gauge through same-turn authority snapshots', () => {
      const { armRetainedPeak } = mountPowerGauge();
      armRetainedPeak(1, 1);
      const sameTurnPower = barSvg('power');
      const subscribers = h.authoritySubscribers.size;
      txHarness.emitServerSnapshot({ intent: 'transmit', observedPtt: 'on' });
      txHarness.emitServerSnapshot({ intent: 'rx', observedPtt: 'off' });
      txHarness.emitServerSnapshot({ intent: 'transmit', observedPtt: 'on' });
      vi.advanceTimersByTime(100);
      flushSync();
      expect(h.authoritySubscribers.size).toBe(subscribers);
      expect(barSvg('power')).toBe(sameTurnPower);
      expect(barFillCount('power')).toBe(1);
      expect(barPeakX('power')).toBe(64);
    });

    it('re-seeds at a new session epoch', () => {
      const { armRetainedPeak } = mountPowerGauge();
      armRetainedPeak(1, 1);
      pushSession({ state: 'connected', epoch: 2 });
      expect(barFillCount('power')).toBe(1);
      expect(barPeakX('power')).toBe(64);
    });

    it('re-seeds at a new provider generation', () => {
      const { armRetainedPeak, setPower } = mountPowerGauge();
      armRetainedPeak(3, 1);
      setPower(25.5, 2);
      expect(barFillCount('power')).toBe(1);
      expect(barPeakX('power')).toBe(64);
    });

    it('clears on disconnect and re-seeds on reconnect', () => {
      const { armRetainedPeak } = mountPowerGauge();
      armRetainedPeak(4, 2);
      pushSession({ state: 'disconnected', epoch: 5 });
      expect(barFillCount('power')).toBe(0);
      expect(barPeakX('power')).toBeNull();
      pushSession({ state: 'connected', epoch: 6 });
      expect(barFillCount('power')).toBe(1);
      expect(barPeakX('power')).toBe(64);
    });

    it('keeps the gauge mounted and in place while its reading goes stale', () => {
      const { armRetainedPeak } = mountPowerGauge();
      armRetainedPeak(7, 2);
      const mountedPower = barSvg('power');
      const preStaleFill = barFillCount('power');
      const preStalePeakX = barPeakX('power');
      const state = h.state as ServerState;
      h.state = {
        ...state,
        fieldStatus: {
          ...state.fieldStatus,
          // Keep the same calibration quality the meter already had — only
          // freshness flips. Dropping `quality` here would hide the R29 bug
          // this test exists to witness behind an unrelated "no calibration
          // evidence" gap.
          powerMeter: { ...state.fieldStatus!.powerMeter, freshness: 'stale' },
        },
      };
      push({ intent: 'transmit', observedPtt: 'on' });
      // R29 (MOR-2425): a stale reading stays observed and keeps its value —
      // it greys out only on a real disconnect or structural absence, neither
      // of which applies here. The meter stays operational, so its DOM node
      // is never torn down, and `meterField`'s calibrated domain (fixed
      // alongside `bar-meter-projector.ts`'s own R29 fix) keeps the gauge
      // fill and peak marker exactly where they were the instant before.
      expect(barSvg('power')).toBe(mountedPower);
      expect(q('[data-testid="meter-power"]')!.dataset.observed).toBe('true');
      expect(barFillCount('power')).toBe(preStaleFill);
      expect(barPeakX('power')).toBe(preStalePeakX);
    });
  });

  // MUTATION KILLED: giving the meters surface a `data-zone-id` of its own.
  // This mount is bare because a STANDALONE render resolves no surface plan
  // (`useSurfacePlan()` falls back to `NO_PLAN`), so `zoneOwning()` answers
  // `null` whatever any manifest declares — not because the zone is
  // undeclared program-wide. `desktop-v2` has declared a `meters` zone since
  // MOR-1341 (S5); the dual composition's own layout
  // (`dual-receiver-cockpit.ts`) declares none. The zone schema stays
  // config-free (risk R3) either way.
  it('binds no zone id to the meters surface in either composition', () => {
    render({ strips: 'dual' });
    const zones = [...target.querySelectorAll<HTMLElement>('[data-zone-id]')]
      .map((el) => el.dataset.zoneId);
    expect(zones).toEqual(['primary-vfo', 'secondary-vfo', 'global', 'rx-tx']);
    expect(q('[data-testid="meters-surface"]')!.closest('[data-zone-id]')).toBeNull();
  });
});

// ── 2. Carry-forward (1): TX truth comes from the App authority, not ptt ──

describe('meter TX relevance follows the App TX authority and nothing else', () => {
  // MUTATION KILLED: reading the raw transmit wire bit anywhere on this path
  // (`state.ptt`) — the MOR-1235 disagreement. The bit is flipped to `true`
  // here while the App authority stays idle; the meters must not notice.
  it('ignores the raw transmit wire bit entirely', () => {
    render();
    const before = { rf: rfState(), tiles: relevance() };
    h.state = liveState(true, { ptt: true } as Partial<ServerState>);
    push({});
    expect(rfState()).toBe(before.rf);
    expect(rfState()).toBe('receiving');
    expect(relevance()).toEqual(before.tiles);
  });

  // MUTATION KILLED: any second derivation — a surface that computed relevance
  // itself would not move when the ONLY thing that changed is the authority.
  //
  // `swr` is deliberately absent from the `[data-meter-tile]` loop below
  // (MOR-2250 PR 2): it no longer has its own tile — it renders on the
  // S-meter's shared bar (`data-testid="meter-signal"`'s `<svg
  // data-lower-fault>`), whose own `data-relevant` is the S-meter's, not
  // SWR's. `relevance()` can't see it because there's no `[data-meter-tile]`
  // for it to read; the composed-tree "no second derivation" guarantee for
  // SWR specifically is re-asserted just below instead, through the real
  // rendered `data-lower-fault` attribute on the same mounted tree — not a
  // unit-level mock. (`MetersSurface.isolated.test.ts` and
  // `LinearSMeter.lower-scale.test.ts` separately cover the fault VALUE
  // logic at the unit level; this block only needs to prove the composed
  // tree wires the same authority through to this DOM location.)
  it('flips every TX-gated meter when the App authority says the radio is transmitting', () => {
    render();
    expect(rfState()).toBe('receiving');
    const rx = relevance();
    expect(rx.signal).toBe('true');
    expect(rx.power).toBe('false');
    expect(qSvg('[data-testid="meter-signal"] svg')!.dataset.lowerFault).toBe('false');

    push({ intent: 'transmit', observedPtt: 'on' });
    expect(rfState()).toBe('transmitting');
    const tx = relevance();
    expect(tx.signal).toBe('false');
    for (const field of ['power', 'alc', 'drainCurrent', 'compression']) {
      expect(tx[field]).toBe('true');
    }
    // Vd is the station supply rail, relevant in every RF state.
    expect(tx.drainVoltage).toBe('true');
    // SWR's own relevance flip reaches the shared bar's `data-lower-fault`
    // through the same real authority chain — still `'false'` here (no fault
    // condition set up in this scenario), but present and boolean-valued,
    // proving the composed tree actually renders it rather than losing the
    // attribute entirely once SWR left the `[data-meter-tile]` loop.
    expect(qSvg('[data-testid="meter-signal"] svg')!.dataset.lowerFault).toBe('false');
  });

  // MUTATION KILLED: collapsing doubt onto 'receiving' — the boolean
  // `txActive` shape the shipped v2 dock uses, and the reason MOR-1235 could
  // hide. A held key the readback has not confirmed must not read as RX.
  // MOR-5433 round 2: the readback (not the `transmit` intent) drives the
  // state — held with the readback still off reads `unknown`, never `TX`,
  // and the TX meters stay relevant because the transmitter may be live.
  it('renders a held key the readback has not confirmed as unknown, never as receiving', () => {
    render();
    push({ intent: 'transmit', observedPtt: 'off' });
    expect(rfState()).toBe('unknown');
    expect(rfState()).not.toBe('receiving');
    expect(relevance().power).toBe('true');
  });
});

// ── 3. Carry-forward (4): the cold-start unknown window ──────────────────

describe('the cold-start window renders fail-closed', () => {
  // MUTATION KILLED: defaulting an unknown authority to 'receiving' (RX
  // styling on a radio that may be keyed), or suppressing the surface until
  // the authority speaks (a flash of nothing, then a reflow).
  it('renders the surface with rfState unknown before the authority has spoken', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'unknown' });
    render();
    expect(q('[data-testid="meters-surface"]')).not.toBeNull();
    expect(rfState()).toBe('unknown');
    expect(Object.keys(relevance()).length).toBeGreaterThan(0);
  });

  // The adapter emits NO meters group without a TX authority snapshot, so the
  // "no honest relevance can be stated" case is absence, not a guess.
  it('never renders RX styling while the RF state is unknown', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'unknown' });
    render();
    expect(target.innerHTML).not.toContain('data-rf-state="receiving"');
  });
});

// ── 4. R9: native meters add no radio-command path ───────────────────────

describe('the native meters surface adds no control and no TX path', () => {
  it('keeps exactly one key/unkey authority in the composed tree', () => {
    render();
    expect(target.querySelectorAll('[data-testid="rx-tx-surface"]')).toHaveLength(1);
    expect(target.querySelectorAll('[data-testid="rx-tx-key"]')).toHaveLength(1);
    expect(target.querySelectorAll('[data-testid="rx-tx-unkey"]')).toHaveLength(1);
  });

  // MUTATION KILLED: a native/default meters surface that grew a source-select
  // or radio-command control. The separately tested public meter appearance
  // may expose only its host-owned local peak-reset lease.
  it('contributes no focusable control with no selected meter appearance', () => {
    render({ strips: 'dual' });
    const surface = q('[data-testid="meters-surface"]')!;
    expect(surface.querySelectorAll('button, input, select, a[href], [tabindex]'))
      .toHaveLength(0);
    expect(txHarness.trace()).toEqual([]);
  });
});

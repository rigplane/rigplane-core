/**
 * MOR-1092 — the LCD/scope presentation entrypoints migrated to the semantic
 * VFO / RX-TX surfaces, mirroring the MOR-1065 desktop slice.
 *
 * SAFETY-ADJACENT. The LCD entrypoints carry TX indication and the audio-FFT
 * stream, so four things must hold at once:
 *   1. the semantic surfaces own VFO/TX in the LCD chrome, and nothing in the
 *      layout ships a second PTT affordance or a second split/dual-watch
 *      truth (the duplicate ownership MOR-1099 exists to retire);
 *   2. the retained legacy amber glass still UPDATES from live state — the
 *      MOR-557 lesson (a panel left wired to a path nobody feeds is a dead
 *      panel that looks alive);
 *   3. the App-global Toast / power overlay / TX lamp stay singular and
 *      global (MOR-1059) — the LCD used to host duplicates;
 *   4. the LCD's audio-FFT demand keeps its handle identity: acquired exactly
 *      once per lifecycle, released exactly once, and never disturbed by the
 *      semantic subtree (MOR-1086 doctrine, ResourceDemand handle identity).
 *
 * Each test's doc line names the mutation it exists to kill.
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
    /** [resource, consumer] pairs, in order, against the fake App session. */
    acquired: [] as [string, string][],
    released: [] as unknown[],
    leases: [] as unknown[],
    /** PTT style the fake runtime reports; the latch default matches
     *  production unless a test opts into the momentary hold. */
    pttStyle: 'latch' as 'latch' | 'momentary',
  };
  return {
    ...box,
    /**
     * A stand-in App resource session with the one property under test:
     * every acquisition returns its OWN lease object, so a release can be
     * matched back to the exact binding it cancels (the identity trap).
     */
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
      // MOR-1312 slice 12B: `SemanticRadioSurfaces`'s scope-display snapshot
      // reads `runtime.scope.hardwareScopeConnected` directly.
      hardwareScopeConnected: false,
    },
    /**
     * The runtime facade is REACTIVE, not a plain getter box: the MOR-557
     * pin below turns on state actually propagating into a mounted panel, and
     * a non-reactive stub would pass that test for the wrong reason (nothing
     * ever re-renders, so nothing can go stale). Same `createSubscriber`
     * idiom the MOR-1086 App-level suite uses for capabilities. The promise
     * is memoised so all three mocked specifiers share ONE runtime object.
     */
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
          get pttStyle() { subscribe(); return h.pttStyle; },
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
          // MOR-1312 slice 12B: the scope-display snapshot (the FIFTH
          // adapter argument) — no fixture here declares a scope capability.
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

function publishAuthority(): void {
  const next = {
    state: h.state, caps: h.caps,
    session: { state: 'disconnected' as const, epoch: -1 },
    rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
  };
  for (const subscriber of h.authoritySubscribers) subscriber(next);
}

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
import SemanticRadioSurfaces from '../../wiring/SemanticRadioSurfaces.svelte';
import { hasCapability } from '$lib/stores/capabilities.svelte';
import { topologyFixtures, type TopologyFixtureId } from '../../../semantic/fixtures/topologies';
import { loadSkin } from '../../../skins/registry';

type Variant = 'cockpit' | 'scope';
type LcdVariant = Variant | 'unified-instrument' | 'panadapter-first';
const VARIANTS: readonly Variant[] = ['cockpit', 'scope'];

const fresh = { storePath: 'x', observed: true, freshness: 'fresh', availability: 'available' };
const slot = (freqHz: number) => ({ freqHz, mode: 'USB', filterNum: 1, dataMode: 0 });
// main_sub carries ONE unslotted receiver-level VFO per receiver.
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

/**
 * `VfoControlPanel` reads its per-button gates off `caps.capabilities`
 * (`toVfoControlProps`), not off the `hasCapability` store helper — so the
 * soft-button assertions below drive the real production gate.
 */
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

let mounted: ReturnType<typeof mount>[] = [];
let target: HTMLElement;

function render(variant: LcdVariant = 'cockpit'): HTMLElement {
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
  h.caps = capsFor('2/main_sub');
  h.audioFft = false;
  h.acquired = [];
  h.released = [];
  h.leases = [];
  h.pttStyle = 'latch';
  h.scope.registerPresentationDriver.mockClear();
  h.scope.stream.mockClear();
  vi.mocked(hasCapability).mockReturnValue(false);
  // The amber glass draws into a canvas behind a ResizeObserver; jsdom has
  // neither. Both are inert here — this suite measures ownership, not pixels.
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

describe('the canonical skin loader reaches the migrated entrypoint (MOR-2425)', () => {
  // MUTATION KILLED: a canonical loader pointing at the wrong LCD wrapper.
  // Layout registration alone proves nothing about what is on screen, so this
  // mounts what production loadSkin actually resolves and checks the variant.
  it.each([
    ['cockpit', 'lcd-cockpit'],
    ['scope', 'lcd-scope'],
  ] as const)('"%s" resolves to the migrated LCD entrypoint', async (variant, skinId) => {
    const Entrypoint = await loadSkin(skinId);
    target = document.createElement('div');
    document.body.appendChild(target);
    mounted.push(mount(Entrypoint, { target }));
    flushSync();

    expect(target.querySelector(`.lcd-frame[data-lcd-variant="${variant}"]`)).not.toBeNull();
    expect(target.querySelector('[data-testid="semantic-radio-surfaces"]')).not.toBeNull();
    expect(target.querySelector('[data-panel-id="tx"]')).toBeNull();
  });
});

describe('the migrated LCD entrypoints own VFO/TX through the semantic surfaces', () => {
  it.each(VARIANTS)('mounts VFO in the %s variant\'s control column and RX/TX in the centre bar', (variant) => {
    const t = render(variant);
    const column = t.querySelector('.content-right')!;
    expect(column.querySelector('[data-testid="semantic-radio-surfaces"]')).not.toBeNull();
    expect(column.querySelector('[data-testid="vfo-surface"]')).not.toBeNull();
    // MOR-6666: the Key control moved to the centre-column bar — moved, not
    // copied — so the scrolling column keeps VFO but no RX/TX surface.
    expect(column.querySelector('[data-testid="rx-tx-surface"]')).toBeNull();
    expect(t.querySelector('[data-testid="lcd-tx-bar"] [data-testid="rx-tx-surface"]')).not.toBeNull();
  });

  // MOR-1413: the retained radio-operation menu is the first top-right block;
  // semantic VFO/TX facts follow it without changing either component's owner.
  it.each(VARIANTS)('places the existing VFO menu first in the %s top-right column', (variant) => {
    const column = render(variant).querySelector('.content-right')!;
    const menu = column.querySelector('.vfo-ctrl-panel')!;
    const semantic = column.querySelector('[data-testid="semantic-radio-surfaces"]')!;

    expect(column.firstElementChild).toBe(menu);
    expect(menu.compareDocumentPosition(semantic) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
  });

  // MUTATION KILLED: adding the surfaces alongside the legacy TX panel. The
  // LCD would then ship two PTT affordances — the exact duplicate ownership
  // MOR-1099 exists to retire, on the layout that also renders TX indication.
  it.each(VARIANTS)('renders no legacy TX panel in the %s variant', (variant) => {
    const t = render(variant);
    expect(t.querySelector('[data-panel-id="tx"]')).toBeNull();
    expect(t.querySelector('.tx-panel')).toBeNull();
  });

  // MUTATION KILLED: leaving VfoControlPanel's SPLIT/DW buttons in place. The
  // semantic VFO surface now renders those same two facts as tri-state
  // switches, so the layout would present one fact through two affordances
  // that can disagree.
  it('drops the VFO facts the semantic surface now owns, keeping the rest of the soft-button panel', () => {
    // Every gate the panel can open — so an unsuppressed panel would render
    // DW and SPLIT here, and their absence is a decision, not a missing cap.
    h.caps = capsFor('2/main_sub', ['split', 'dual_watch', 'rit', 'tuner']);
    const t = render();
    const panel = t.querySelector('.vfo-ctrl-panel')!;
    const labels = [...panel.querySelectorAll('button')].map((b) => b.textContent?.trim());
    // Retained: no semantic equivalent exists for these yet (MOR-1084 parity).
    expect(labels).toEqual(['A↔B', 'A=B', 'XIT', 'CLR', 'TUNE']);
    // ...and the surface really is the one presenting the two dropped facts.
    expect(t.querySelector('[data-vfo-split]')).not.toBeNull();
    expect(t.querySelector('[data-vfo-dual-watch]')).not.toBeNull();
  });

  // MUTATION KILLED: widening the TX suppression to the sidebar's whole
  // `showTx` branch, which also guards CW.
  it('keeps the CW panel, which shares the sidebar\'s TX branch', () => {
    vi.mocked(hasCapability).mockImplementation((tag: string) => tag === 'cw');
    const t = render();
    expect(t.querySelector('[data-panel-id="cw"]')).not.toBeNull();
    expect(t.querySelector('[data-panel-id="tx"]')).toBeNull();
  });

  it.each(VARIANTS)('leaves the %s variant\'s LCD chrome intact', (variant) => {
    const t = render(variant);
    expect(t.querySelector('.lcd-layout')).not.toBeNull();
    expect(t.querySelector(`.lcd-frame[data-lcd-variant="${variant}"]`)).not.toBeNull();
    expect(t.querySelector('.lcd-control-strip')).not.toBeNull();
    expect(t.querySelector('.content-left .left-sidebar')).not.toBeNull();
    expect(t.querySelector('.content-right .right-sidebar')).not.toBeNull();
    expect(t.querySelector('.vfo-ctrl-panel')).not.toBeNull();
    // Non-TX sidebar panels are untouched by the TX suppression.
    expect(t.querySelector('[data-panel-id="rx-audio"]')).not.toBeNull();
    expect(t.querySelector('[data-panel-id="memory"]')).not.toBeNull();
  });

  it.each(['1/single', '1/ab', '2/ab_shared', '2/main_sub'] as const)(
    'renders safely on the %s topology the manifest declares', (id) => {
      h.caps = capsFor(id);
      const t = render();
      expect(t.querySelectorAll('[data-vfo-tile]')).toHaveLength(topologyFixtures[id].vfos.length);
      expect(t.querySelector('[data-testid="rx-tx-surface"]')).not.toBeNull();
    },
  );

  it('renders the LCD chrome but no surfaces when capabilities have not loaded', () => {
    h.caps = null;
    const t = render();
    expect(t.querySelector('.lcd-frame')).not.toBeNull();
    expect(t.querySelector('[data-testid="vfo-surface"]')).toBeNull();
    expect(t.querySelector('[data-testid="rx-tx-surface"]')).toBeNull();
  });
});

describe('the LCD transmit bar (MOR-6666)', () => {
  // MUTATION KILLED: rendering the bar as a second Key/Unkey pair beside the
  // column's. The bar moves the single RX/TX authority — one Key, one Unkey,
  // both in the bar, none left in the scrolling column.
  it.each(VARIANTS)('the %s variant keeps exactly one Key and one Unkey, both in the bar', (variant) => {
    const t = render(variant);
    expect(t.querySelectorAll('[data-testid="rx-tx-key"]')).toHaveLength(1);
    expect(t.querySelectorAll('[data-testid="rx-tx-unkey"]')).toHaveLength(1);
    const bar = t.querySelector('[data-testid="lcd-tx-bar"]')!;
    expect(bar.querySelector('[data-testid="rx-tx-key"]')).not.toBeNull();
    expect(bar.querySelector('[data-testid="rx-tx-unkey"]')).not.toBeNull();
    // The bar sits in the centre column, under the glass and its toolbar.
    expect(bar.closest('.content-center')).not.toBeNull();
    const glass = t.querySelector('.content-center .lcd-slot')!;
    const strip = t.querySelector('.content-center .lcd-control-strip')!;
    expect(glass.compareDocumentPosition(bar) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
    expect(strip.compareDocumentPosition(bar) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
    // Nothing key/unkey remains in the scrolling right column.
    const column = t.querySelector('.content-right')!;
    expect(column.querySelector('[data-testid="rx-tx-key"]')).toBeNull();
    expect(column.querySelector('[data-testid="rx-tx-unkey"]')).toBeNull();
    // The right column keeps its other controls.
    expect(column.querySelector('[data-testid="vfo-surface"]')).not.toBeNull();
  });

  // The bar is shared LCD chrome, not per-topology: one- and two-receiver
  // radios key through the same single control.
  it.each(['1/single', '1/ab', '2/ab_shared', '2/main_sub'] as const)(
    'one Key and one Unkey in the bar on the %s topology', (id) => {
      h.caps = capsFor(id);
      const t = render();
      expect(t.querySelectorAll('[data-testid="rx-tx-key"]')).toHaveLength(1);
      expect(t.querySelectorAll('[data-testid="rx-tx-unkey"]')).toHaveLength(1);
      const bar = t.querySelector('[data-testid="lcd-tx-bar"]')!;
      expect(bar.querySelector('[data-testid="rx-tx-key"]')).not.toBeNull();
      expect(bar.querySelector('[data-testid="rx-tx-unkey"]')).not.toBeNull();
    },
  );

  // A radio without transmit keeps the bar's emergency stop: Unkey is never
  // gated, while the Key button stays absent. The fixture derives both halves
  // from one capability set without 'tx' — the server derives both from one
  // set too, so a set that still listed 'tx' would not be receive-only.
  it('a radio without transmit keeps Unkey, and only Unkey, in the bar', () => {
    const full = capsFor('1/single');
    const capabilities = full.capabilities.filter((tag) => tag !== 'tx');
    h.caps = { ...full, capabilities, tx: capabilities.includes('tx') } satisfies Capabilities;
    const t = render();
    expect(t.querySelector('[data-testid="rx-tx-key"]')).toBeNull();
    expect(t.querySelectorAll('[data-testid="rx-tx-unkey"]')).toHaveLength(1);
    const bar = t.querySelector('[data-testid="lcd-tx-bar"]')!;
    expect(bar.querySelector('[data-testid="rx-tx-unkey"]')).not.toBeNull();
  });

  // MUTATION KILLED: the deferred bar body dropping the TX-adjacent notices —
  // a failed key would then leave the bar silent while the stop stays buried
  // in the scrolling column the bar was built to replace.
  it('shows the failed-TX recovery note exactly once, inside the bar', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'unknown', releaseRequired: true, lastError: 'release failed' });
    const t = render();
    const notes = t.querySelectorAll('[data-testid="tx-fault-recovery"]');
    expect(notes).toHaveLength(1);
    const bar = t.querySelector('[data-testid="lcd-tx-bar"]')!;
    expect(bar.contains(notes[0])).toBe(true);
  });

  // MUTATION KILLED: tearing the layout down while a momentary hold is down
  // and never releasing it — the radio would stay keyed after its control
  // is gone. The hold outlives its button, so the detach must end it as an
  // automatic (operator-did-not-ask) release.
  it('unmounting while a momentary key is held releases it', () => {
    h.pttStyle = 'momentary';
    const t = render();
    const key = t.querySelector<HTMLButtonElement>('[data-testid="rx-tx-key"]')!;
    expect(key.getAttribute('aria-label')).toBe('Hold to talk');
    key.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 1 }));
    flushSync();
    expect(txHarness.trace()).toEqual([{ transport: 'ws', operation: 'ptt_on' }]);
    unmount(mounted.pop()!);
    flushSync();
    expect(txHarness.trace()).toEqual([
      { transport: 'ws', operation: 'ptt_on' },
      { transport: 'ws', operation: 'ptt_off' },
    ]);
  });
});

describe('no dead-panel regression in the retained legacy glass (MOR-557 class)', () => {
  // MUTATION KILLED: freezing the amber glass behind a snapshot taken at
  // mount, or leaving it wired to a legacy mirror nobody feeds any more. A
  // panel that renders once and never updates looks alive and is not.
  it.each(VARIANTS)('the %s glass still re-renders from live runtime state', (variant) => {
    const t = render(variant);
    const digits = () => {
      const active = t.querySelector('.lcd-freq .freq-active')!;
      return [...active.querySelectorAll('.seg-mhz, .seg-khz, .seg-hz')]
        .map((s) => s.textContent).join('.');
    };
    expect(digits()).toBe('14.250.000');

    h.state = liveState(21300000);
    publishAuthority();
    h.notify();
    flushSync();
    expect(digits()).toBe('21.300.000');
  });

  // The retained soft-button panel reads through its adapter, not a mirror:
  // a capability change must reach it without a remount.
  it('the retained VFO soft-button panel still tracks capability changes', () => {
    const t = render();
    const labels = () =>
      [...t.querySelectorAll('.vfo-ctrl-panel button')].map((b) => b.textContent?.trim());
    expect(labels()).not.toContain('TUNE');

    h.caps = capsFor('2/main_sub', ['tuner']);
    publishAuthority();
    h.notify();
    flushSync();
    expect(labels()).toContain('TUNE');
  });
});

describe('App-global singletons stay global (MOR-1059)', () => {
  // MUTATION KILLED: reintroducing a layout-local Toast, power overlay or TX
  // lamp while migrating. AppGlobalHost is a sibling of the presentation, so
  // a local copy would duplicate on screen and be recreated on every swap.
  it.each(VARIANTS)('the %s variant hosts none of the App-global surfaces', (variant) => {
    const t = render(variant);
    for (const testid of ['app-global-host', 'global-tx-indication', 'global-tx-fault', 'global-power-off']) {
      expect(t.querySelector(`[data-testid="${testid}"]`)).toBeNull();
    }
    expect(t.querySelector('.toast-container')).toBeNull();
    expect(t.querySelector('.power-off-overlay')).toBeNull();
  });
});

describe('TX authority: the LCD consumes one App-root managed controller', () => {
  const click = (testId: 'rx-tx-key' | 'rx-tx-unkey') => {
    (target.querySelector(`[data-testid="${testId}"]`) as HTMLButtonElement).click();
    flushSync();
  };

  it('emits TRANSMIT without inventing state before the server snapshot arrives', () => {
    const t = render();
    expect(t.querySelector('[data-testid="rx-tx-state"]')?.getAttribute('data-rf')).toBe('receiving');
    click('rx-tx-key');
    expect(txHarness.trace()).toEqual([{ transport: 'http', operation: 'transmit_on' }]);
    expect(t.querySelector('[data-testid="rx-tx-state"]')?.getAttribute('data-rf')).toBe('receiving');

    txHarness.emitServerSnapshot({ intent: 'transmit', observedPtt: 'on' });
    flushSync();
    expect(t.querySelector('[data-testid="rx-tx-state"]')?.getAttribute('data-rf')).toBe('transmitting');
  });

  it('keeps one controller identity across an LCD presentation switch without TX writes', () => {
    render('cockpit');
    // The semantic RX/TX surface, the status-bar TOT presentation and the
    // Amber cockpit/scope face (MOR-2855: the LCD TX look reads the managed
    // snapshot) are independent consumers of the one injected App-root
    // facade.
    expect(txHarness.listenerCount()).toBe(3);
    unmount(mounted.pop()!);
    expect(txHarness.listenerCount()).toBe(0);
    render('scope');
    expect(txHarness.listenerCount()).toBe(3);
    expect(txHarness.trace()).toEqual([]);
  });

  it.each(['unified-instrument', 'panadapter-first'] as const)(
    'mounts one status-bar TOT consumer for %s through the same facade',
    (variant) => {
      const t = render(variant);
      expect(t.querySelectorAll('[data-testid="managed-tot-status"]')).toHaveLength(1);
      expect(t.querySelectorAll('[data-testid="managed-tot-trigger"]')).toHaveLength(1);
      expect(t.querySelectorAll('[data-testid="managed-tot-control"]')).toHaveLength(0);
      expect(txHarness.listenerCount()).toBe(2);

      t.querySelector<HTMLButtonElement>('[data-testid="managed-tot-trigger"]')!.click();
      flushSync();
      expect(t.querySelectorAll('[data-testid="managed-tot-control"]')).toHaveLength(1);

      const input = t.querySelector<HTMLInputElement>('[data-testid="managed-tot-draft"]')!;
      input.value = '';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      t.querySelector<HTMLButtonElement>('[data-testid="managed-tot-save"]')!.click();

      expect(txHarness.trace()).toEqual([
        { transport: 'http', operation: 'set_tot', configuredSeconds: null },
      ]);
    },
  );

  it.each([
    ['momentary PTT', { intent: 'ptt', observedPtt: 'on' }],
    ['canonical TRANSMIT', { intent: 'transmit', observedPtt: 'on' }],
    ['server release debt', { intent: 'rx', observedPtt: 'off', releaseRequired: true }],
  ] as const)('maps explicit Unkey for %s to exactly one HTTP ForceOFF', (_label, snapshot) => {
    txHarness.emitServerSnapshot(snapshot);
    render();
    click('rx-tx-unkey');
    expect(txHarness.trace()).toEqual([{ transport: 'http', operation: 'force_off' }]);
  });
});

describe('scope continuity in the LCD (MOR-1086 doctrine, handle identity)', () => {
  // The LCD's audio-FFT viewers are the amber glass and the sidebar's audio
  // scope — exactly the two `skins/registry.ts` documents for this family.
  //
  // MUTATION KILLED: the migration adding a THIRD viewer, or demanding
  // `hardware-scope` (which no LCD variant renders, and which the MOR-1086
  // sweep relies on the LCD not holding).
  it.each(VARIANTS)('the %s variant takes only the two documented audio-FFT leases', (variant) => {
    h.audioFft = true;
    render(variant);
    expect(h.acquired).toEqual([
      ['audio-fft', variant === 'scope' ? 'AmberScope' : 'AmberCockpit'],
      ['audio-fft', 'AudioSpectrumPanel'],
    ]);
    expect(h.acquired.map(([resource]) => resource)).not.toContain('hardware-scope');
    expect(h.scope.registerPresentationDriver).toHaveBeenCalledWith(h.presentationResources);
  });

  // MUTATION KILLED: releasing a re-derived or shared lease object rather
  // than the binding that was acquired — a reused handle leaks one binding
  // and leaves the stream demanded by a subtree that is gone. Set equality
  // (not order) is the honest claim: each acquisition is released once.
  it('releases exactly the lease objects it acquired, each once, on teardown', () => {
    h.audioFft = true;
    render();
    expect(h.leases).toHaveLength(2);
    expect(new Set(h.leases).size).toBe(2);   // distinct handles, not one reused

    unmount(mounted.pop()!);

    expect(h.released).toHaveLength(2);
    expect(new Set(h.released)).toEqual(new Set(h.leases));
  });

  // MUTATION KILLED: giving the semantic surfaces their own resource demand.
  // They are destroyed and recreated on every presentation swap and on every
  // TX-authority churn, so any demand they held would bounce the LCD's live
  // FFT stream. The demand belongs to the glass, which the swap keeps.
  it('the semantic surfaces hold no App resource of their own', () => {
    h.audioFft = true;
    const surfaceTarget = document.createElement('div');
    document.body.appendChild(surfaceTarget);
    const surfaces = mount(SemanticRadioSurfaces, { target: surfaceTarget });
    flushSync();
    expect(h.acquired).toEqual([]);

    unmount(surfaces);
    expect(h.released).toEqual([]);
  });
});

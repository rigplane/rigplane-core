/**
 * MOR-1307 — the semantic band surface wired into `SemanticRadioSurfaces`.
 *
 * `semantic/__tests__/BandSurface.test.ts` proves what the surface does with a
 * view model. This file proves what only the composed tree can prove, using the
 * REAL command bus, the REAL adapter and the REAL surface — only the transport
 * and runtime SEAMS are spied:
 *
 *   (a) THE MOUNTING CANON. The surface is control-bearing (band buttons, a
 *       frequency field, a Set button) and the dual composition's only layout
 *       (`dual-receiver-cockpit.ts`) declares no `band` zone,
 *       so it must NOT appear in the dual composition — and the pin renders the
 *       dual composition with caps that DO emit the group, because a fixture
 *       that cannot see the surface is the bug, not the proof (MOR-1304 §1).
 *   (b) THE WRONG-VFO CLASS (MOR-1322 B1). Every intent this surface can fire
 *       lands on the ACTIVE receiver. The no-BSR band fallback in particular
 *       must NOT take `makeBandHandlers`' own `receiver: 0` path while SUB is
 *       active.
 *   (c) The intents are the SHIPPED command vocabulary, not a v3 fork.
 *   (d) The wiring's own active-receiver guard is independent of the surface's.
 *   (e) The structural gate: a radio with no declared frequency range renders
 *       the pre-1307 element shape exactly.
 *
 * Isolated pool by name (`*.component.test.ts`), per the MOR-1272 doctrine.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, unmount } from 'svelte';
// @ts-expect-error -- Svelte's reactive test proxy is intentionally internal.
import { proxy } from 'svelte/internal/client';
import { t } from '$lib/i18n';
import ic7300Caps from '$lib/runtime/adapters/__tests__/fixtures/ic7300-capabilities.json';
import ftx1Caps from '$lib/runtime/adapters/__tests__/fixtures/ftx1-capabilities.json';
import g7250Caps from '$lib/runtime/adapters/__tests__/fixtures/g7250-capabilities.json';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import type { RxAudioTargetSnapshot } from '$lib/stores/audio.svelte';


const h = vi.hoisted(() => ({
  state: null as unknown,
  caps: null as unknown,
  controlSession: { state: 'connected', epoch: 1 } as
    { state: 'connected' | 'disconnected'; epoch: number },
  authoritySubscribers: new Set<(next: {
    state: unknown; caps: unknown;
    session: { state: 'connected' | 'disconnected'; epoch: number };
    rxAudioTarget: RxAudioTargetSnapshot;
  }) => void>(),
  txController: null as ManagedAppTxController | null,
  audio: { muted: false, rxEnabled: true, volume: 42 },
  audioConnected: true,
  rxEnabled: true,
  finiteAppearance: false,
  selectedPresentationId: undefined as string | undefined,
}));

vi.mock('../../../component-kits/activation', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../component-kits/activation')>();
  const renderer = await import('../../../primitives/control-instruments/__tests__/support/FiniteControlRendererFixture.svelte');
  return {
    ...actual,
    getSelectedPresentationId: () => h.selectedPresentationId,
    getSelectedFiniteControlAppearance: () => h.finiteAppearance ? {
      name: 'Band authority probe', action: renderer.default,
      toggle: renderer.default, choice: renderer.default,
    } : undefined,
  };
});

vi.mock('$lib/transport/ws-client', () => ({ sendCommand: vi.fn() }));
vi.mock('$lib/runtime/commands/radio-intents', async () => {
  const { sendCommand } = await import('$lib/transport/ws-client');
  return {
    dispatchRadioIntent: ({ name, params }: { name: string; params: Record<string, unknown> }) => {
      sendCommand(name, params);
      return { id: `test-${name}`, name, params, originalEpoch: h.controlSession.epoch, status: 'pending' };
    },
    currentControlSessionEpoch: () => h.controlSession.epoch,
    notifyOperator: vi.fn(),
  };
});
vi.mock('$lib/stores/radio.svelte', () => ({
  getRadioState: vi.fn(() => h.state),
  subscribeRadioState: vi.fn(() => () => {}),
  getActiveReceiver: vi.fn(() => {
    const state = h.state as ServerState | null;
    return state?.active === 'SUB' ? state.sub ?? null : state?.main ?? null;
  }),
  patchActiveReceiver: vi.fn(), patchRadioState: vi.fn(), patchReceiver: vi.fn(),
}));
vi.mock('$lib/stores/capabilities.svelte', () => ({
  capabilitiesMatchGeneration: vi.fn(() => true),
  getCapabilities: vi.fn(() => h.caps),
  getControlRange: vi.fn(() => null),
  getKeyboardConfig: vi.fn(() => null),
  getSmeterCalibration: vi.fn(() => null),
  getSmeterRedline: vi.fn(() => null),
  getScopeSource: vi.fn(() => null),
  hasAnyScope: vi.fn(() => false),
}));
vi.mock('$lib/audio/audio-manager', () => ({
  audioManager: {
    get rxEnabled() { return h.rxEnabled; },
    startRx: vi.fn(), stopRx: vi.fn(), setRxVolume: vi.fn(), setAudioConfig: vi.fn(),
  },
}));
vi.mock('$lib/runtime/frontend-runtime', () => ({
  runtime: {
    bootstrap: async () => async () => {},
    onTxAudioDied: () => () => {},
    get state() { return h.state; },
    get caps() { return h.caps; },
    get controlSession() { return h.controlSession; },
    subscribeControlAuthority(handler: (typeof h.authoritySubscribers extends Set<infer T> ? T : never)) {
      h.authoritySubscribers.add(handler);
      handler({
        state: h.state, caps: h.caps, session: h.controlSession,
        rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
      });
      return () => { h.authoritySubscribers.delete(handler); };
    },
    get audio() { return h.audio; },
    get connectionAudio() { return h.audioConnected; },
    get rxEnabled() { return h.rxEnabled; },
    setVolume: vi.fn(), setMuted: vi.fn(), setRxLive: vi.fn(), setRxVolume: vi.fn(),
    // MOR-1312 slice 12B (rebase fix): the wiring now also hands the adapter
    // a scope-display snapshot (the FIFTH argument). This file tests band, so
    // this stays on its pre-1312 path regardless of these values.
    get defaultScopeStatus() {
      return {
        source: null, available: false, resourceSelected: false, demand: 0,
        lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
      };
    },
    get scope() { return { hardwareScopeConnected: false }; },
  },
}));
vi.mock('$lib/runtime', async () => ({
  runtime: (await import('$lib/runtime/frontend-runtime')).runtime,
}));
vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => h.txController,
  provideManagedAppTxHost: () => ({ refreshAuthority: vi.fn(), dispose: vi.fn() }),
}));
// Only for the rows that mount the real App: what it owns beside the presentation.
vi.mock('$lib/runtime/system-controller', () => ({
  systemController: { registerPreDisconnectBarrier: vi.fn() },
}));
vi.mock('$lib/runtime/swap-bridge', () => ({ acquireSwapBridge: () => () => {} }));
vi.mock('$lib/stores/band-plan-region.svelte', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/stores/band-plan-region.svelte')>(),
  loadReceiveBandPlanSegments: async () => {},
}));
vi.mock('$lib/media/media-session', () => ({ initMediaSession: vi.fn(), destroyMediaSession: vi.fn() }));
vi.mock('../../../AppGlobalHost.svelte', async () => ({
  default: (await import('../../layout/__tests__/SpectrumPanelStub.svelte')).default,
}));
vi.mock('$lib/local-extensions/LocalExtensionsHost.svelte', async () => ({
  default: (await import('../../layout/__tests__/SpectrumPanelStub.svelte')).default,
}));
vi.mock('$lib/runtime/adapters/mod-input-tx-guard.svelte', () => ({
  deriveModInputTxGuardProps: () => ({ visible: false, sourceLabel: 'MIC' }),
  getModInputTxGuardHandlers: () => ({ onSetLan: vi.fn(), onDismiss: vi.fn() }),
}));

import { sendCommand } from '$lib/transport/ws-client';
import { notifyOperator } from '$lib/runtime/commands/radio-intents';
import SemanticRadioSurfaces, { type ExternalPresentation } from '../SemanticRadioSurfaces.svelte';
import FrequencyEntryDialog from '../../../semantic/FrequencyEntryDialog.svelte';
import { SURFACE_PLAN_CONTEXT_KEY, type SurfacePlan } from '../../../presentation/workspace/resolution';
import FaceA from '../../../../component-kit-api/fixtures/external-kit/src/FaceA.svelte';
import FixtureFrequencyRenderer from '../../../../component-kit-api/fixtures/external-kit/src/FixtureFrequencyRenderer.svelte';
import FixtureSignalMeter from '../../../../component-kit-api/fixtures/external-kit/src/FixtureSignalMeter.svelte';
import FixtureLevelMeter from '../../../../component-kit-api/fixtures/external-kit/src/FixtureLevelMeter.svelte';
import {
  commitExternalPresentationBatch, prepareExternalPresentationBatch, type ExternalPresentationRecord,
} from '../../../skins/registry';
import KeyboardHandler from '../../layout/KeyboardHandler.svelte';
import type { KeyboardConfig } from '../../layout/keyboard-map';
import HostedRadioLayoutFixture from '../../layout/__tests__/fixtures/HostedRadioLayoutFixture.svelte';
import { BROADCAST_LW_MW_BANDS, BROADCAST_SW_BANDS } from '../../controls/broadcast-presets';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import { makeBandHandlers, makeVfoHandlers } from '$lib/runtime/commands/panel-commands';
import {
  resetRetainedInvocations, retainedInvocations,
} from '../../../primitives/control-instruments/__tests__/support/FiniteControlRendererFixture.svelte';
import {
  acknowledgeCommand, beginCommand, confirmCommand, failCommand, resetCommandLifecycle,
} from '$lib/stores/commands.svelte';

const fresh = {
  storePath: 'x', observed: true, freshness: 'fresh', availability: 'available',
  lastObservedMonotonic: 1,
};
const slot = (freqHz: number) => ({ freqHz, mode: 'USB', filterNum: 1, dataMode: 0 });

/** MAIN sits at 14.250 (inside the 20m TX segment), SUB at 7.100 (inside 40m). */
function liveState(over: Partial<ServerState> = {}): ServerState {
  const paths = ['active', 'split', 'dualWatch', 'txTarget', 'dataOffModInput'];
  for (const rx of ['main', 'sub']) {
    paths.push(`${rx}.freqHz`, `${rx}.mode`, `${rx}.filter`, `${rx}.activeSlot`);
    for (const v of ['vfoA', 'vfoB']) {
      paths.push(`${rx}.${v}.freqHz`, `${rx}.${v}.mode`, `${rx}.${v}.filterNum`);
    }
  }
  const receiver = (hz: number) => ({
    ...slot(hz), vfoA: slot(hz), vfoB: slot(hz + 50000), activeSlot: 'A', filter: 1,
  });
  return {
    providerGeneration: 1,
    active: 'MAIN', split: false, dualWatch: false, ptt: false, dataOffModInput: 5,
    txTarget: { status: 'known', receiver: 'MAIN', slot: 'A', frequencyHz: 14250000 },
    main: receiver(14250000), sub: receiver(7100000),
    ...over,
    fieldStatus: Object.fromEntries(paths.map((p) => [p, fresh])),
  } as unknown as ServerState;
}

/** `freqRanges` is the band group's WHOLE evidence gate — the cockpit
 *  fixture's `freqRanges: []` is exactly the blindness MOR-1304 §1 recorded,
 *  so this fixture declares a real plan and the dual-absence pin is real. */
const BAND_PLAN = [{
  start: 30000, end: 60000000,
  bands: [
    { name: '40m', start: 7000000, end: 7300000, default: 7100000, bsrCode: 2 },
    { name: '20m', start: 14000000, end: 14350000, default: 14195000, bsrCode: 5 },
    // No BSR — the `set_freq` fallback path, i.e. the wrong-VFO hazard.
    { name: 'MW', start: 520000, end: 1710000, default: 1000000 },
  ],
}];

const liveCaps = (freqRanges: unknown[]): Capabilities => ({
  providerGeneration: 1,
  model: 'fixture', scope: false, audio: true, tx: true,
  capabilities: ['audio', 'tx', 'dual_rx'], audioTxRequiredModInputSource: 5,
  receivers: 2, vfoScheme: 'main_sub', freqRanges, modes: [], filters: [],
  audioConfig: { sampleRate: 48000, channels: 1, codecs: ['pcm16'] },
  webrtc: { available: false, enabled: false },
  txBands: [
    { start: 7000000, end: 7200000, name: '40m' },
    { start: 14000000, end: 14350000, name: '20m' },
  ],
  scopeSource: null, audioFftAvailable: false,
} as unknown as Capabilities);

let target: HTMLDivElement;
let component: ReturnType<typeof mount> | null = null;
let txHarness: ManagedAppTxHarness;

function publishAuthority(): void {
  for (const subscriber of h.authoritySubscribers) {
    subscriber({
      state: h.state, caps: h.caps, session: h.controlSession,
      rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
    });
  }
}

function render(props: {
  strips?: 'single' | 'dual'; bandPermitCaption?: boolean; deferRxTx?: boolean;
  vfoAppearance?: 'semantic' | 'sdr' | 'standard';
} = {}): void {
  target = document.createElement('div');
  document.body.appendChild(target);
  component = mount(SemanticRadioSurfaces, { target, props });
  flushSync();
}

const q = <T extends HTMLElement>(sel: string) => target.querySelector(sel) as T | null;
const el = (id: string) => q<HTMLElement>(`[data-testid="band-${id}"]`);
const btn = (id: string) => q<HTMLButtonElement>(`[data-testid="band-${id}"]`);
const setFreqCalls = () => vi.mocked(sendCommand).mock.calls.filter(([n]) => n === 'set_freq');
const setDirectFreqCalls = () => vi.mocked(sendCommand).mock.calls.filter(([n]) => n === 'set_vfo_freq');

function typeFrequency(value: string): void {
  const input = q<HTMLInputElement>('[data-testid="band-entry-input"]')!;
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

beforeEach(() => {
  txHarness = new ManagedAppTxHarness();
  h.txController = txHarness.controller;
  h.state = liveState();
  h.caps = liveCaps(BAND_PLAN);
  h.controlSession = { state: 'connected', epoch: 1 };
  h.finiteAppearance = false;
  resetRetainedInvocations();
  resetCommandLifecycle();
  vi.mocked(sendCommand).mockClear();
});

describe('fixed-slot frequency entry overlay', () => {
  function directState(withDisplayContract = false): ServerState {
    const current = liveState();
    return { ...current, ...(withDisplayContract ? { stateContractVersion: 1 as const } : {}),
      sub: undefined, main: {
      ...current.main!, activeSlot: 'A',
      vfoA: slot(14_250_000), vfoB: slot(7_074_000),
    } } as unknown as ServerState;
  }
  function directCaps(withDisplayContract = false): Capabilities {
    return { ...liveCaps(BAND_PLAN), capabilities: ['audio', 'tx', 'vfo_freq_direct'],
      ...(withDisplayContract ? { stateContractVersion: 1 as const } : {}),
      receivers: 1, vfoScheme: 'ab' };
  }

  function beginSubmittedDirectCommand() {
    const [, params] = setDirectFreqCalls().at(-1)!;
    if (params === undefined) throw new Error('direct frequency params missing');
    return beginCommand({
      id: 'test-set_vfo_freq', name: 'set_vfo_freq', params,
      originalEpoch: h.controlSession.epoch,
    });
  }

  it('writes the unselected role without selecting a letter', () => {
    const base = directState(true);
    h.state = {
      ...base,
      main: { ...base.main!, activeSlot: null, unselectedVfo: slot(7_074_000) },
      fieldStatus: {
        ...base.fieldStatus,
        'main.unselectedVfo.freqHz': base.fieldStatus!['main.vfoB.freqHz'],
      },
    } as ServerState;
    h.caps = { ...directCaps(true), vfoReadback: 'selected_unselected' };
    render({ vfoAppearance: 'standard' });
    const trigger = q<HTMLElement>('[data-vfo-slot="unselected"] [data-vfo-freq]')!;
    expect(trigger.getAttribute('aria-label')).toBe('Set frequency — Unselected VFO');
    trigger.querySelector<HTMLElement>('.freq')!.click();
    flushSync();
    expect(q<HTMLElement>('[role="dialog"]')?.textContent).toContain('MAIN unselected VFO');
    typeFrequency('7.075');
    btn('entry-set')!.click();
    expect(setDirectFreqCalls()).toEqual([['set_vfo_freq', {
      freq: 7_075_000, receiver: 0, slot: 'unselected', expected_active_slot: 'selected', provider_generation: 1,
    }]]);
    expect(vi.mocked(sendCommand).mock.calls.some(([name]) => name === 'set_vfo')).toBe(false);
  });

  it('opens from inactive B separator and dispatches B without selecting it', () => {
    h.state = directState(true); h.caps = directCaps(true);
    render({ vfoAppearance: 'standard' });
    const separator = q<HTMLElement>('[data-vfo-slot="B"] [data-vfo-freq] .sep')!;
    expect(separator).not.toBeNull();
    separator.click();
    flushSync();
    expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();
    const dialog = q<HTMLElement>('[data-testid="frequency-entry-dialog-panel"]')!;
    expect(dialog.textContent).toContain('MAIN VFO B');
    const input = dialog.querySelector<HTMLInputElement>('[data-testid="band-entry-input"]')!;
    input.value = '7.075'; input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    dialog.querySelector<HTMLButtonElement>('[data-testid="band-entry-set"]')!.click();
    expect(setDirectFreqCalls()).toEqual([['set_vfo_freq', {
      freq: 7_075_000, receiver: 0, slot: 'B', expected_active_slot: 'A', provider_generation: 1,
    }]]);
    expect(vi.mocked(sendCommand).mock.calls.some(([name]) => name === 'set_vfo')).toBe(false);
  });

  it.each(['Escape', 'backdrop'] as const)(
    'restores focus to the real inactive B readout after %s close without commands',
    async (closeWith) => {
      h.state = directState(true); h.caps = directCaps(true);
      render({ vfoAppearance: 'standard' });
      const trigger = q<HTMLElement>('[data-vfo-slot="B"] [data-vfo-freq]')!;
      const readout = trigger.querySelector<HTMLElement>('.freq')!;
      const digit = readout.querySelector<HTMLElement>('.digit')!;

      expect(trigger.getAttribute('role')).toBe('button');
      expect(trigger.getAttribute('aria-label')).toBe('Set frequency — MAIN B');
      expect(readout).not.toBeNull();
      expect(digit).not.toBeNull();
      digit.click();
      flushSync();
      await Promise.resolve();
      const input = q<HTMLInputElement>('[data-testid="band-entry-input"]')!;
      expect(document.activeElement).toBe(input);

      if (closeWith === 'Escape') {
        input.dispatchEvent(new KeyboardEvent('keydown', {
          key: 'Escape', bubbles: true, cancelable: true,
        }));
      } else {
        q<HTMLElement>('[data-testid="frequency-entry-dialog-backdrop"]')!.click();
      }
      flushSync();
      await Promise.resolve();

      expect(q<HTMLElement>('[role="dialog"]')).toBeNull();
      expect(document.activeElement).toBe(trigger);
      expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();
    },
  );

  it('closes and restores focus only after exact-readback confirmation', async () => {
    h.state = directState(true); h.caps = directCaps(true);
    render({ vfoAppearance: 'standard' });
    const trigger = q<HTMLElement>('[data-vfo-slot="B"] [data-vfo-freq]')!;
    trigger.querySelector<HTMLElement>('.freq')!.click();
    flushSync();
    typeFrequency('7.075');
    btn('entry-set')!.click();
    const command = beginSubmittedDirectCommand();
    flushSync();

    expect(q<HTMLElement>('[role="dialog"]')).not.toBeNull();
    acknowledgeCommand(command.id, command.originalEpoch, command.originalEpoch);
    flushSync();
    expect(q<HTMLElement>('[role="dialog"]')?.textContent)
      .toContain('Waiting for the selected VFO readback');

    confirmCommand(command.id, command.originalEpoch, command.originalEpoch);
    flushSync();
    await Promise.resolve();
    expect(q<HTMLElement>('[role="dialog"]')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it('keeps a failed submission open with its error', () => {
    h.state = directState(true); h.caps = directCaps(true);
    render({ vfoAppearance: 'standard' });
    q<HTMLElement>('[data-vfo-slot="B"] [data-vfo-freq] .freq')!.click();
    flushSync();
    typeFrequency('7.075');
    btn('entry-set')!.click();
    const command = beginSubmittedDirectCommand();
    failCommand(command.id, command.originalEpoch, command.originalEpoch, 'Radio rejected frequency');
    flushSync();

    expect(q<HTMLElement>('[role="dialog"]')?.textContent).toContain('Radio rejected frequency');
  });

  it.each(['Enter', ' '] as const)(
    'opens real inactive B entry with %s without tuning or selecting',
    async (key) => {
      h.state = directState(true); h.caps = directCaps(true);
      render({ vfoAppearance: 'standard' });
      const trigger = q<HTMLElement>('[data-vfo-slot="B"] [data-vfo-freq]')!;
      trigger.focus();
      trigger.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }));
      flushSync();
      await Promise.resolve();

      expect(q<HTMLElement>('[data-testid="frequency-entry-dialog-panel"]')).not.toBeNull();
      expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();
      expect(q<HTMLElement>('[data-vfo-slot="B"]')?.getAttribute('data-vfo-active-slot')).toBe('false');
    },
  );

  it('leaves unsupported inactive B on its original non-entry digit path', () => {
    h.state = directState(true);
    h.caps = { ...directCaps(true), capabilities: ['audio', 'tx'] };
    render({ vfoAppearance: 'standard' });
    const wrapper = q<HTMLElement>('[data-vfo-slot="B"] [data-vfo-freq]')!;
    const digit = wrapper.querySelector<HTMLElement>('.digit')!;
    const bubbled = vi.fn();
    wrapper.addEventListener('click', bubbled);

    expect(wrapper.getAttribute('role')).toBeNull();
    expect(wrapper.getAttribute('tabindex')).toBeNull();
    digit.click();

    expect(bubbled).toHaveBeenCalledOnce();
    expect(q<HTMLElement>('[role="dialog"]')).toBeNull();
    expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();
  });

  it('keeps an open draft inert after the captured session changes', () => {
    h.state = directState(); h.caps = directCaps();
    render({ vfoAppearance: 'standard' });
    const digit = document.createElement('span'); digit.className = 'digit';
    q<HTMLElement>('[data-vfo-slot="B"] [data-vfo-freq] .freq')!.append(digit);
    digit.click();
    flushSync();
    h.controlSession = { state: 'connected', epoch: 2 };
    h.state = { ...(h.state as ServerState), providerGeneration: 2 };
    h.caps = { ...(h.caps as Capabilities), providerGeneration: 2 };
    publishAuthority(); flushSync();
    const dialog = q<HTMLElement>('[data-testid="frequency-entry-dialog-panel"]')!;
    const input = dialog.querySelector<HTMLInputElement>('[data-testid="band-entry-input"]')!;
    input.value = '7.075'; input.dispatchEvent(new Event('input', { bubbles: true })); flushSync();
    dialog.querySelector<HTMLButtonElement>('[data-testid="band-entry-set"]')!
      .dispatchEvent(new MouseEvent('click', { bubbles: true }));
    expect(setDirectFreqCalls()).toEqual([]);
  });
});

describe('receiver frequency entry overlay', () => {
  function receiverOverlayState(over: Partial<ServerState> = {}): ServerState {
    return { ...liveState(), stateContractVersion: 1 as const, ...over } as ServerState;
  }

  function receiverOverlayCaps(): Capabilities {
    return { ...liveCaps(BAND_PLAN), stateContractVersion: 1 as const } as Capabilities;
  }

  it.each([
    ['MAIN', 0, '14.260'],
    ['SUB', 1, '7.115'],
  ] as const)('opens from %s digits and sends the explicit receiver target', (receiver, index, inputValue) => {
    h.state = receiverOverlayState();
    h.caps = receiverOverlayCaps();
    render({ vfoAppearance: 'standard' });
    const trigger = q<HTMLElement>(`[data-vfo-receiver="${receiver}"] .digit`)!;
    trigger.click();
    flushSync();
    const dialog = q<HTMLElement>('[data-testid="frequency-entry-dialog-panel"]')!;
    expect(dialog.textContent).toContain(receiver);
    const input = dialog.querySelector<HTMLInputElement>('[data-testid="band-entry-input"]')!;
    input.value = inputValue;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    dialog.querySelector<HTMLButtonElement>('[data-testid="band-entry-set"]')!.click();
    flushSync();
    expect(setFreqCalls()).toEqual([['set_freq', {
      freq: Math.round(Number(inputValue) * 1_000_000), receiver: index,
    }]]);
    expect(q('[role="dialog"]')).toBeNull();
  });

  it('keeps the clicked receiver target when active-receiver truth changes before submit', () => {
    h.state = receiverOverlayState();
    h.caps = receiverOverlayCaps();
    render({ vfoAppearance: 'standard' });
    q<HTMLElement>('[data-vfo-receiver="MAIN"] .digit')!.click();
    flushSync();
    typeFrequency('14.260');
    h.state = receiverOverlayState({ active: 'SUB' } as Partial<ServerState>);
    btn('entry-set')!.click();
    expect(setFreqCalls()).toEqual([['set_freq', { freq: 14_260_000, receiver: 0 }]]);
  });
});

/* ── digits typed on a VFO frequency (MOR-7237) ─────────────────── */

describe('digits typed on a focused VFO frequency open the dialog for that VFO (MOR-7237)', () => {
  const keyboardConfig: KeyboardConfig = {
    leaderKey: 'g', leaderTimeoutMs: 1000, altHints: false, helpTitle: 'Keyboard',
    bindings: [1, 7].map((index) => ({
      id: `band-${index}`, section: 'Band', label: `Band ${index}`, sequence: [String(index)],
      action: 'band_select', params: { index },
    })),
  };
  /** Standard, the LCD side column (semantic tiles, in-page band entry beside
   *  them) and the two-column surface. The last row proves that surface beside a
   *  KeyboardHandler; the shipped dual cockpit mounts none and has its own row. */
  const compositions = [
    ['Standard', { vfoAppearance: 'standard' }],
    ['LCD', { deferRxTx: true }],
    ['the two-column surface beside a keyboard handler', { strips: 'dual' }],
  ] as const;
  const onAction = vi.fn();
  let keyboard: ReturnType<typeof mount> | null = null;

  function open(props: Parameters<typeof render>[0]): void {
    render(props);
    mountKeyboard();
  }
  function mountKeyboard(): void {
    keyboard = mount(KeyboardHandler, { target: document.body, props: { config: keyboardConfig, onAction } });
    flushSync();
  }
  beforeEach(() => { onAction.mockClear(); vi.mocked(notifyOperator).mockClear(); });
  afterEach(() => {
    if (keyboard) unmount(keyboard);
    keyboard = null;
  });

  const dialog = () => q<HTMLElement>('[data-testid="frequency-entry-dialog-panel"]');
  const field = () => dialog()!.querySelector<HTMLInputElement>('[data-testid="band-entry-input"]')!;

  // `[tabindex]`, not "0": a readout with no value leaves the Tab order but still
  // takes focus from a click, and keeps the focus it had.
  function focusReadout(tile: string): HTMLElement {
    const readout = q<HTMLElement>(
      `.vfo-tile${tile} [data-vfo-freq][tabindex], .vfo-tile${tile} [data-vfo-freq] [tabindex]`,
    )!;
    readout.focus();
    expect(document.activeElement).toBe(readout);
    return readout;
  }

  /** One real key press: keydown on the focused element, the character inserted
   *  at the caret unless it was prevented, then the gap before the next event,
   *  in which a browser runs only microtasks. */
  async function press(key: string, init: KeyboardEventInit = {}): Promise<KeyboardEvent> {
    const focused = document.activeElement ?? document.body;
    const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init });
    focused.dispatchEvent(event);
    if (!event.defaultPrevented && focused instanceof HTMLInputElement && key.length === 1) {
      focused.setRangeText(key, focused.selectionStart!, focused.selectionEnd!, 'end');
      focused.dispatchEvent(new Event('input', { bubbles: true }));
    }
    await new Promise((resolve) => setTimeout(resolve, 0));
    return event;
  }
  const type = async (keys: string) => { for (const key of keys) await press(key); };

  const mainSubState = (over: Partial<ServerState> = {}) =>
    ({ ...liveState(over), stateContractVersion: 1 }) as ServerState;
  const mainSubCaps = (over: Partial<Capabilities> = {}) =>
    ({ ...liveCaps(BAND_PLAN), stateContractVersion: 1, ...over }) as Capabilities;
  function abState(): ServerState {
    const current = mainSubState();
    return { ...current, sub: undefined, main: {
      ...current.main!, activeSlot: 'A', vfoA: slot(14_250_000), vfoB: slot(7_074_000),
    } } as unknown as ServerState;
  }
  const abCaps = (over: Partial<Capabilities> = {}) => mainSubCaps({
    capabilities: ['audio', 'tx', 'vfo_freq_direct'], receivers: 1, vfoScheme: 'ab', ...over,
  } as Partial<Capabilities>);
  function relativeState(): ServerState {
    const base = abState();
    return { ...base,
      main: { ...base.main!, activeSlot: null, unselectedVfo: slot(7_074_000) },
      fieldStatus: { ...base.fieldStatus, 'main.unselectedVfo.freqHz': fresh },
    } as unknown as ServerState;
  }

  describe.each(compositions)('%s', (_name, props) => {
    it.each([['MAIN', 0], ['SUB', 1]] as const)(
      'types 7100 on the %s readout and tunes that receiver', async (receiver, index) => {
        h.state = mainSubState(); h.caps = mainSubCaps();
        open(props);
        focusReadout(`[data-vfo-receiver="${receiver}"]`);

        await type('7100');

        expect(dialog()!.textContent).toContain(`Set frequency — ${receiver}`);
        expect(document.activeElement).toBe(field());
        expect(field().value).toBe('7100');
        expect(field().selectionStart).toBe(4);
        expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();

        await press('Enter');

        expect(setFreqCalls()).toEqual([['set_freq', { freq: 7_100_000, receiver: index }]]);
        expect(dialog()).toBeNull();
        expect(onAction).not.toHaveBeenCalled();
        expect(notifyOperator).not.toHaveBeenCalled();
      },
    );

    it('closes on Escape, sends nothing and gives focus back to the readout', async () => {
      h.state = mainSubState(); h.caps = mainSubCaps();
      open(props);
      const readout = focusReadout('[data-vfo-receiver="SUB"]');
      await type('71');
      await press('Escape');

      expect(dialog()).toBeNull();
      expect(document.activeElement).toBe(readout);
      expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();

      await press('1');
      expect(field().value).toBe('1');
    });
  });

  it.each([
    ['A', 'Standard', { vfoAppearance: 'standard' }], ['B', 'Standard', { vfoAppearance: 'standard' }],
    ['A', 'LCD', {}],
  ] as const)('aims at VFO %s of a one-receiver radio in %s', async (id, _name, props) => {
    h.state = abState(); h.caps = abCaps();
    open(props);
    focusReadout(`[data-vfo-slot="${id}"]`);
    await type('7100');
    expect(dialog()!.textContent).toContain(`Set frequency — MAIN VFO ${id}`);
    await press('Enter');
    expect(setDirectFreqCalls()).toEqual([['set_vfo_freq', {
      freq: 7_100_000, receiver: 0, slot: id, expected_active_slot: 'A', provider_generation: 1,
    }]]);
    expect(setFreqCalls()).toEqual([]);
  });

  it.each(['selected', 'unselected'] as const)('aims at the %s VFO without naming a letter', async (role) => {
    h.state = relativeState(); h.caps = abCaps({ vfoReadback: 'selected_unselected' });
    open({ vfoAppearance: 'standard' });
    focusReadout(`[data-vfo-slot="${role}"]`);
    await type('7100');
    expect(dialog()!.textContent).toContain(`MAIN ${role} VFO`);
    expect(dialog()!.textContent).not.toMatch(/VFO [AB]/);
    await press('Enter');
    expect(setDirectFreqCalls()).toEqual([['set_vfo_freq', {
      freq: 7_100_000, receiver: 0, slot: role, expected_active_slot: 'selected', provider_generation: 1,
    }]]);
  });

  it('replaces a draft left in the in-page entry, and types into the dialog', async () => {
    h.state = mainSubState(); h.caps = mainSubCaps();
    open({});
    typeFrequency('14.305');
    focusReadout('[data-vfo-receiver="SUB"]');
    await type('71');
    expect(field().value).toBe('71');
    expect(dialog()!.contains(document.activeElement)).toBe(true);
  });

  it('opens once for a held digit', async () => {
    h.state = mainSubState(); h.caps = mainSubCaps();
    open({ vfoAppearance: 'standard' });
    focusReadout('[data-vfo-receiver="MAIN"]');
    expect((await press('7', { repeat: true })).defaultPrevented).toBe(true);
    expect(dialog()).toBeNull();
    await press('7');
    await press('7', { repeat: true });
    expect(target.querySelectorAll('[role="dialog"]')).toHaveLength(1);
    expect(onAction).not.toHaveBeenCalled();
  });

  it.each([
    ['the active VFO', () => {
      const current = h.state as ServerState;
      h.state = { ...current, main: { ...current.main!, activeSlot: 'B' } };
    }],
    ['the radio', () => {
      h.state = { ...(h.state as ServerState), providerGeneration: 2 };
      h.caps = { ...(h.caps as Capabilities), providerGeneration: 2 };
    }],
    ['the session', () => { h.controlSession = { state: 'connected', epoch: 2 }; }],
  ])('sends nothing when %s changes while the dialog is open', async (_name, change) => {
    h.state = abState(); h.caps = abCaps();
    open({ vfoAppearance: 'standard' });
    focusReadout('[data-vfo-slot="A"]');
    await type('7100');
    const input = field(), set = dialog()!.querySelector<HTMLButtonElement>('[data-testid="band-entry-set"]')!;
    change();
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    set.click();
    publishAuthority(); flushSync();
    btn('entry-set')?.click();
    expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();
  });

  it('sends nothing when the target receiver is gone while the dialog is open', async () => {
    h.state = mainSubState(); h.caps = mainSubCaps();
    open({ vfoAppearance: 'standard' });
    focusReadout('[data-vfo-receiver="SUB"]');
    await type('7100');
    expect(field().value).toBe('7100');
    h.state = { ...mainSubState(), sub: undefined } as unknown as ServerState;
    h.caps = mainSubCaps({ receivers: 1, vfoScheme: 'single', capabilities: ['audio', 'tx'] } as Partial<Capabilities>);
    await press('Enter');
    expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();
  });

  /** The reason reaches the operator through the announced notice; the empty
   *  code keeps the already localized text (`Toast.svelte: renderToast`). */
  async function expectRefusal(tile: string, reason: string): Promise<void> {
    const readout = focusReadout(tile);
    expect((await press('7')).defaultPrevented).toBe(true);
    expect(dialog()).toBeNull();
    expect(document.activeElement).toBe(readout);
    expect(vi.mocked(notifyOperator).mock.calls).toEqual([['warning', t(reason), '']]);
    expect(t(reason)).not.toMatch(/missing:|VFO A/);
    expect(onAction).not.toHaveBeenCalled();
    expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();
  }

  describe.each([['Standard', { vfoAppearance: 'standard' }], ['LCD', {}]] as const)(
    'says why it cannot open in %s', (_name, props) => {
      it('the radio has no direct entry for its A/B pair', async () => {
        h.state = abState(); h.caps = abCaps({ capabilities: ['audio', 'tx'] });
        open(props);
        await expectRefusal('[data-vfo-slot="A"]', 'core.disabledReason.missing');
      });

      it('two receivers that share one A/B pair', async () => {
        h.state = mainSubState(); h.caps = mainSubCaps({ vfoScheme: 'ab_shared' });
        open(props);
        await expectRefusal('[data-vfo-receiver="MAIN"]', 'core.disabledReason.missing');
      });

      it('the radio has not named the slot the readout shows', async () => {
        const base = abState();
        h.state = { ...base, main: { ...base.main!, vfoA: null, vfoB: null, activeSlot: null } } as unknown as ServerState;
        h.caps = abCaps();
        open(props);
        await expectRefusal('[data-vfo-slot="unknown"]', 'core.vfo.ops.identityUnknownReason');
      });

      it('the active receiver is not known', async () => {
        h.state = mainSubState(); h.caps = mainSubCaps();
        open(props);
        h.state = mainSubState({ active: undefined });
        await expectRefusal('[data-vfo-receiver="MAIN"]', 'core.band.entry.reason.receiverUnconfirmed');
      });

      it('the link is down', async () => {
        h.state = mainSubState(); h.caps = mainSubCaps();
        open(props);
        h.controlSession = { state: 'disconnected', epoch: 1 };
        await expectRefusal('[data-vfo-receiver="MAIN"]', 'core.toast.commandNotSentReconnecting');
      });
    },
  );

  it('says why for a click too', () => {
    h.state = mainSubState(); h.caps = mainSubCaps();
    open({ vfoAppearance: 'standard' });
    h.controlSession = { state: 'disconnected', epoch: 1 };
    q<HTMLElement>('[data-vfo-receiver="MAIN"] .digit')!.click();
    flushSync();
    expect(dialog()).toBeNull();
    expect(notifyOperator).toHaveBeenCalledExactlyOnceWith(
      'warning', t('core.toast.commandNotSentReconnecting'), '',
    );
  });

  it('refuses a receiver the radio cannot use right now', () => {
    h.state = mainSubState(); h.caps = mainSubCaps({ capabilities: ['audio', 'tx'] });
    open({ vfoAppearance: 'standard' });
    q<HTMLElement>('[data-vfo-receiver="SUB"] .digit')!.click();
    flushSync();
    expect(dialog()).toBeNull();
    expect(notifyOperator).toHaveBeenCalledExactlyOnceWith(
      'warning', t('core.vfo.select.receiverUnavailableReason'), '',
    );
  });

  /** A readout whose VFO is "the one in use": the radio can switch it between
   *  A and B without any change in the name the dialog shows. */
  const singleCaps = () => mainSubCaps({
    capabilities: ['audio', 'tx', 'vfo'], receivers: 1, vfoScheme: 'single',
  } as Partial<Capabilities>);
  const singleState = () => ({ ...mainSubState(), sub: undefined }) as unknown as ServerState;
  const AUTHORITY_CHANGED = 'Radio authority changed. Close this dialog and open it again.';
  const live = () => h.state as unknown as {
    main: Record<string, unknown>; sub: Record<string, unknown>; fieldStatus: Record<string, unknown>;
  };
  const unread = { ...fresh, observed: false, freshness: 'unknown', availability: 'missing' };

  function expectHeldOpen(reason: string): void {
    expect(vi.mocked(sendCommand)).not.toHaveBeenCalled();
    expect(dialog()).not.toBeNull();
    expect(dialog()!.textContent).toContain(reason);
  }

  describe.each([
    ['the one readout of a one-receiver radio', 'MAIN', 'main', singleState, singleCaps],
    ['the SUB readout of a two-receiver radio', 'SUB', 'sub', mainSubState, mainSubCaps],
  ] as const)('the radio switches A/B under %s', (_name, receiver, key, state, caps) => {
    const readout = `[data-vfo-receiver="${receiver}"]`;
    const index = receiver === 'MAIN' ? 0 : 1;

    it.each([
      ['to the other letter', (rx: Record<string, unknown>) => { rx.activeSlot = 'B'; }],
      ['to no letter', (rx: Record<string, unknown>) => { rx.activeSlot = null; }],
    ] as const)('%s: says so at once and sends nothing', async (_change, change) => {
      h.state = proxy(state()); h.caps = caps();
      open({ vfoAppearance: 'standard' });
      focusReadout(readout);
      await type('7100');
      expect(dialog()!.textContent).not.toContain(AUTHORITY_CHANGED);
      change(live()[key]);
      flushSync();
      expectHeldOpen(AUTHORITY_CHANGED);
      await press('Enter');
      btn('entry-set')?.click();
      flushSync();
      expectHeldOpen(AUTHORITY_CHANGED);
    });

    it('sends nothing and says so when the change is seen only on Enter', async () => {
      h.state = state(); h.caps = caps();
      open({ vfoAppearance: 'standard' });
      focusReadout(readout);
      await type('7100');
      h.state = { ...state(), [key]: { ...state()[key]!, activeSlot: 'B' } };
      await press('Enter');
      expectHeldOpen(AUTHORITY_CHANGED);
    });

    it('still sends when only the age of the same letter changes', async () => {
      h.state = proxy(state()); h.caps = caps();
      open({ vfoAppearance: 'standard' });
      focusReadout(readout);
      await type('7100');
      live().fieldStatus[`${key}.activeSlot`] = { ...fresh, freshness: 'stale' };
      flushSync();
      await press('Enter');
      expect(setFreqCalls()).toEqual([['set_freq', { freq: 7_100_000, receiver: index }]]);
      expect(dialog()).toBeNull();
    });
  });

  it.each(['selected', 'unselected'] as const)('sends nothing to the %s VFO once the reported letter changes', async (role) => {
    const base = relativeState();
    h.state = proxy({ ...base, main: { ...base.main!, activeSlot: 'A' } });
    h.caps = abCaps({ vfoReadback: 'selected_unselected' });
    open({ vfoAppearance: 'standard' });
    focusReadout(`[data-vfo-slot="${role}"]`);
    await type('7100');
    expect(dialog()!.textContent).toContain(`MAIN ${role} VFO`);
    live().main.activeSlot = 'B';
    flushSync();
    expectHeldOpen(AUTHORITY_CHANGED);
    await press('Enter');
    expectHeldOpen(AUTHORITY_CHANGED);
  });

  it('sends where the radio never reports a letter', async () => {
    h.state = proxy(singleState()); h.caps = singleCaps();
    live().fieldStatus['main.activeSlot'] = { ...unread };
    open({ vfoAppearance: 'standard' });
    focusReadout('[data-vfo-receiver="MAIN"]');
    await type('7100');
    await press('Enter');
    expect(setFreqCalls()).toEqual([['set_freq', { freq: 7_100_000, receiver: 0 }]]);
  });

  describe('the frequency of the target receiver is not available', () => {
    const reason = 'core.memory.window.saveDisabledUnknown';
    const loseFrequency = () => {
      live().sub.freqHz = null;
      live().fieldStatus['sub.freqHz'] = { ...unread };
    };

    it('keeps the dialog open with the reason when it is lost after opening', async () => {
      h.state = proxy(mainSubState()); h.caps = mainSubCaps();
      open({ vfoAppearance: 'standard' });
      focusReadout('[data-vfo-receiver="SUB"]');
      await type('7100');
      loseFrequency();
      flushSync();
      expectHeldOpen(t(reason));
      await press('Enter');
      expectHeldOpen(t(reason));
    });

    it('keeps the dialog open with the reason when the loss is seen only on Enter', async () => {
      h.state = mainSubState(); h.caps = mainSubCaps();
      open({ vfoAppearance: 'standard' });
      focusReadout('[data-vfo-receiver="SUB"]');
      await type('7100');
      h.state = mainSubState();
      loseFrequency();
      await press('Enter');
      expectHeldOpen(t(reason));
    });

    it('says why instead of opening', async () => {
      h.state = mainSubState(); h.caps = mainSubCaps();
      loseFrequency();
      open({ vfoAppearance: 'standard' });
      await expectRefusal('[data-vfo-receiver="SUB"]', reason);
    });

    it('sends when only the mode is unread', async () => {
      h.state = mainSubState(); h.caps = mainSubCaps();
      live().sub.mode = null;
      live().fieldStatus['sub.mode'] = { ...unread };
      open({ vfoAppearance: 'standard' });
      focusReadout('[data-vfo-receiver="SUB"]');
      await type('7100');
      await press('Enter');
      expect(setFreqCalls()).toEqual([['set_freq', { freq: 7_100_000, receiver: 1 }]]);
    });
  });

  // A hosted face places `receiver.mainFrequency()` with no VFO tile around it.
  function openFace(frequency?: typeof FixtureFrequencyRenderer): void {
    const presentation = { component: FaceA, isCurrent: () => true, record: { appearances: {
      frequency, meter: { signal: FixtureSignalMeter, level: FixtureLevelMeter },
    } } } as unknown as ExternalPresentation;
    const plan = new Map([['receiver-zone', ['vfo']]]) as SurfacePlan;
    target = document.createElement('div');
    document.body.appendChild(target);
    component = mount(SemanticRadioSurfaces, {
      target, props: { externalPresentation: presentation },
      context: new Map([[SURFACE_PLAN_CONTEXT_KEY, () => plan]]),
    });
    mountKeyboard();
    expect(q('.vfo-tile')).toBeNull();
  }
  function focusHandle(index: number): HTMLElement {
    const readout = target.querySelectorAll('.receiver')[index]!
      .querySelector<HTMLElement>('[tabindex], [data-fixture-frequency] button')!;
    readout.focus();
    expect(document.activeElement).toBe(readout);
    return readout;
  }
  describe.each([
    ['the Standard readout', undefined], ['the readout of an external kit', FixtureFrequencyRenderer],
  ] as const)('a bare frequency handle drawn with %s', (_name, frequency) => {
    it.each([['MAIN', 0], ['SUB', 1]] as const)('types 7100 on %s and tunes it', async (receiver, index) => {
      h.state = mainSubState(); h.caps = mainSubCaps();
      openFace(frequency);
      const readout = focusHandle(index);
      await type('7');
      expect(dialog()!.textContent).toContain(`Set frequency — ${receiver}`);
      await press('Escape');
      expect(document.activeElement).toBe(readout);

      await type('7100');
      await press('Enter');

      expect(target.querySelectorAll('[role="dialog"]')).toHaveLength(0);
      expect(setFreqCalls()).toEqual([['set_freq', { freq: 7_100_000, receiver: index }]]);
      expect(onAction).not.toHaveBeenCalled();
      expect(notifyOperator).not.toHaveBeenCalled();
    });

    it('aims at the slot of its active record', async () => {
      h.state = abState(); h.caps = abCaps();
      (h.state as ServerState).main!.activeSlot = 'B';
      openFace(frequency);
      focusHandle(0);
      await type('7100');
      expect(dialog()!.textContent).toContain('Set frequency — MAIN VFO B');
      await press('Enter');
      expect(setDirectFreqCalls()).toEqual([['set_vfo_freq', {
        freq: 7_100_000, receiver: 0, slot: 'B', expected_active_slot: 'B', provider_generation: 1,
      }]]);
    });
  });

  it('says why on a bare handle whose slot the radio has not named', async () => {
    const base = abState();
    h.state = { ...base, main: { ...base.main!, vfoA: null, vfoB: null, activeSlot: null } } as unknown as ServerState;
    h.caps = abCaps();
    openFace();
    const readout = focusHandle(0);
    expect((await press('7')).defaultPrevented).toBe(true);
    expect(dialog()).toBeNull();
    expect(document.activeElement).toBe(readout);
    expect(vi.mocked(notifyOperator).mock.calls).toEqual([
      ['warning', t('core.vfo.ops.identityUnknownReason'), ''],
    ]);
    expect(onAction).not.toHaveBeenCalled();
  });

  // The App itself, its own selection and loader, and nothing added by hand:
  // neither of these compositions mounts a KeyboardHandler.
  describe('in the compositions the App mounts without a KeyboardHandler', () => {
    afterEach(() => {
      h.selectedPresentationId = undefined;
      window.history.replaceState(null, '', '/');
    });
    function selectExternalFace(): void {
      const batch = prepareExternalPresentationBatch([{
        id: 'mor-7237-face', kind: 'external-instruments-v1', layoutId: 'desktop-v2', resources: [],
        loader: async () => FaceA,
        appearances: { meter: { signal: FixtureSignalMeter, level: FixtureLevelMeter } },
      } as unknown as ExternalPresentationRecord]);
      commitExternalPresentationBatch(batch);
      h.selectedPresentationId = 'mor-7237-face';
    }

    it.each([
      ['an external hosted face', selectExternalFace, '[data-external-face="a"]',
        '.receiver:nth-of-type(2) [data-vfo-freq] [tabindex]'],
      ['the dual cockpit', () => window.history.replaceState(null, '', '/?layout=dual-receiver-cockpit'),
        '[data-testid="dual-receiver-cockpit"]',
        '.vfo-tile[data-vfo-receiver="SUB"] [data-vfo-freq] [tabindex]'],
    ] as const)('types 7100 on SUB in %s and tunes it', async (_name, select, root, readoutSelector) => {
      h.state = mainSubState(); h.caps = mainSubCaps();
      select();
      const { default: App } = await import('../../../App.svelte');
      target = document.createElement('div');
      document.body.appendChild(target);
      component = mount(App, { target });
      await vi.waitFor(() => { flushSync(); expect(q(root)).not.toBeNull(); }, { timeout: 20_000 });
      const readout = q<HTMLElement>(readoutSelector)!;
      readout.focus();
      expect(document.activeElement).toBe(readout);

      await press('7');
      expect(dialog()?.textContent).toContain('Set frequency — SUB');
      await type('100');
      expect(field().value).toBe('7100');
      await press('Enter');

      expect(setFreqCalls()).toEqual([['set_freq', { freq: 7_100_000, receiver: 1 }]]);
      expect(dialog()).toBeNull();
    }, 30_000);
  });

  // The field starts with the typed digit and the next key continues it, also
  // over a draft the field kept.
  it('the dialog starts with the typed text and the caret after it', async () => {
    target = document.createElement('div');
    document.body.appendChild(target);
    const filled = createRawSnippet(() => ({
      render: () => '<div><input data-dialog-input value="14.305"></div>',
    }));
    component = mount(FrequencyEntryDialog, {
      target, props: { open: true, targetLabel: 'VFO B', initialText: '7', children: filled },
    });
    flushSync();
    const input = q<HTMLInputElement>('[data-dialog-input]')!;
    const onInput = vi.fn();
    input.addEventListener('input', onInput);
    await Promise.resolve();
    expect(document.activeElement).toBe(input);
    expect(input.value).toBe('7');
    expect([input.selectionStart, input.selectionEnd]).toEqual([1, 1]);
    expect(onInput).toHaveBeenCalledOnce();
  });

  it.each(['textarea', 'select', 'contenteditable'] as const)('leaves a digit typed in a %s beside the panel there', async (kind) => {
    h.state = mainSubState(); h.caps = mainSubCaps();
    open({ vfoAppearance: 'standard' });
    const beside = document.createElement(kind === 'contenteditable' ? 'div' : kind);
    if (kind === 'contenteditable') { beside.setAttribute('contenteditable', 'true'); beside.tabIndex = 0; }
    document.body.appendChild(beside);
    beside.focus();
    expect(document.activeElement).toBe(beside);
    expect((await press('7')).defaultPrevented).toBe(false);
    expect(dialog()).toBeNull();
    expect(onAction).not.toHaveBeenCalled();
  });

  it('still selects a band for a digit typed outside a frequency', async () => {
    h.state = mainSubState(); h.caps = mainSubCaps();
    open({ vfoAppearance: 'standard' });
    await press('7');
    expect(onAction).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ action: 'band_select', params: { index: 7 } }),
    );
    expect(dialog()).toBeNull();
  });
});

afterEach(() => {
  if (component) unmount(component);
  component = null;
  expect(h.authoritySubscribers.size).toBe(0);
  expect(txHarness.listenerCount()).toBe(0);
  expect(txHarness.trace()).toEqual([]);
  resetCommandLifecycle();
  document.body.innerHTML = '';
});

/* ── (a) THE MOUNTING CANON ─────────────────────────────────────── */

describe('the band surface obeys the zone-mount canon (MOR-1069 / MOR-1304)', () => {
  it('renders it bare in the single composition, outside every zone', () => {
    render();
    expect(el('surface')).not.toBeNull();
    expect(el('surface')!.closest('[data-zone-id]')).toBeNull();
  });

  /**
   * THE DUAL-ABSENCE PIN. MUTATION KILLED: mounting this surface in the dual
   * composition — bare, or through `zoned()`, which renders bare anyway while
   * the cockpit manifest declares no `band` zone (`zoneOwning()` answers
   * `null`). The
   * view model here DOES carry the band group (asserted below via the single
   * composition), so this is not the vacuous green MOR-1304 §1 warned about.
   */
  it('renders NO band surface in the dual composition, zoned or unzoned', () => {
    render({ strips: 'dual' });
    expect(el('surface')).toBeNull();
    expect(target.innerHTML).not.toContain('band-surface');
    expect(target.innerHTML).not.toContain('band-entry');
  });

  it('proves the same view model DOES carry the band group, so the pin is not vacuous', () => {
    render();
    expect(el('surface')).not.toBeNull();
    expect(el('choice-20m')).not.toBeNull();
  });

  it('leaves the cockpit with no focusable control outside a declared zone', () => {
    render({ strips: 'dual' });
    const outside = [...target.querySelectorAll<HTMLElement>('button, input, select, [tabindex]')]
      .filter((node) => node.closest('[data-zone-id]') === null);
    expect(outside).toEqual([]);
  });
});

/* ── (e) the structural gate ────────────────────────────────────── */

describe('the surface mounts only when the view model carries the group', () => {
  it('renders no band surface for a radio that declares no frequency range', () => {
    h.caps = liveCaps([]);
    render();
    expect(el('surface')).toBeNull();
  });
});

/* ── (b) the wrong-VFO dispatch class ───────────────────────────── */

describe('every band intent lands on the ACTIVE receiver (MOR-1322 B1 class)', () => {
  // MUTATION KILLED: the no-BSR fallback left to `makeBandHandlers`, whose own
  // `else` branch sends `set_freq {receiver: 0}` — MAIN — regardless of which
  // receiver is active. With SUB active that tunes the wrong VFO.
  it('routes a no-BSR band pick to the SUB receiver while SUB is active', () => {
    h.state = liveState({ active: 'SUB' } as Partial<ServerState>);
    render();
    btn('choice-MW')!.click();
    flushSync();
    expect(setFreqCalls()).toEqual([['set_freq', { freq: 1000000, receiver: 1 }]]);
  });

  it('routes the same pick to MAIN while MAIN is active', () => {
    render();
    btn('choice-MW')!.click();
    flushSync();
    expect(setFreqCalls()).toEqual([['set_freq', { freq: 1000000, receiver: 0 }]]);
  });

  // MUTATION KILLED: forking the BSR path instead of using the shipped handler.
  it('routes a band WITH a stacking register to the shipped set_band command', () => {
    render();
    btn('choice-20m')!.click();
    flushSync();
    expect(sendCommand).toHaveBeenCalledExactlyOnceWith('set_band', { band: 5 });
  });

  it('routes a typed frequency to the active receiver', () => {
    h.state = liveState({ active: 'SUB' } as Partial<ServerState>);
    render();
    typeFrequency('7150000');
    btn('entry-set')!.click();
    flushSync();
    expect(setFreqCalls()).toEqual([['set_freq', { freq: 7150000, receiver: 1 }]]);
  });
});

describe('the live Band choice host uses current synchronous authority', () => {
  it('re-resolves current defaultHz and BSR payload at invocation before the Svelte flush', () => {
    h.finiteAppearance = true;
    render();
    const invoke = retainedInvocations.get('Band')!;
    h.caps = {
      ...(h.caps as Capabilities),
      freqRanges: [{
        ...BAND_PLAN[0],
        bands: BAND_PLAN[0]!.bands.map(choice => choice.name === '20m'
          ? { ...choice, default: 14225000, bsrCode: 7 } : choice),
      }],
    };
    publishAuthority();
    invoke('20m');
    expect(sendCommand).toHaveBeenCalledExactlyOnceWith('set_band', { band: 7 });

    vi.mocked(sendCommand).mockClear();
    h.caps = {
      ...(h.caps as Capabilities),
      freqRanges: [{
        ...BAND_PLAN[0],
        bands: BAND_PLAN[0]!.bands.map(choice => choice.name === 'MW'
          ? { ...choice, default: 1200000 } : choice),
      }],
    };
    publishAuthority();
    invoke('MW');
    expect(setFreqCalls()).toEqual([['set_freq', { freq: 1200000, receiver: 0 }]]);
  });

  it.each([
    ['null', () => { h.controlSession = { state: 'disconnected', epoch: 1 }; },
      () => { h.controlSession = { state: 'connected', epoch: 1 }; }],
    ['session', () => { h.controlSession = { state: 'connected', epoch: 2 }; },
      () => { h.controlSession = { state: 'connected', epoch: 1 }; }],
    ['provider', () => {
      h.state = { ...(h.state as ServerState), providerGeneration: 2 };
      h.caps = { ...(h.caps as Capabilities), providerGeneration: 2 };
    }, () => {
      h.state = { ...(h.state as ServerState), providerGeneration: 1 };
      h.caps = { ...(h.caps as Capabilities), providerGeneration: 1 };
    }],
    ['topology', () => {
      h.caps = { ...(h.caps as Capabilities), receivers: 1, vfoScheme: 'single' };
    }, () => {
      h.caps = { ...(h.caps as Capabilities), receivers: 2, vfoScheme: 'main_sub' };
    }],
  ] as const)('revokes a retained renderer through a %s A-B-A change pre-flush', (_kind, toB, toA) => {
    h.finiteAppearance = true;
    render();
    const retainedA = retainedInvocations.get('Band')!;

    toB();
    publishAuthority();
    toA();
    publishAuthority();

    retainedA('20m');
    expect(sendCommand).not.toHaveBeenCalled();
    flushSync();
    retainedInvocations.get('Band')?.('20m');
    expect(sendCommand).toHaveBeenCalledExactlyOnceWith('set_band', { band: 5 });
  });

  it.each([
    ['missing state provider generation', () => {
      const { providerGeneration: omitted, ...withoutGeneration } = h.state as ServerState;
      void omitted;
      h.state = withoutGeneration;
    }],
    ['mismatched provider generations', () => {
      h.caps = { ...(h.caps as Capabilities), providerGeneration: 2 };
    }],
  ] as const)('refuses retained Band invocation with %s before publication', (_kind, invalidate) => {
    h.finiteAppearance = true;
    render();
    const retainedA = retainedInvocations.get('Band')!;

    invalidate();
    retainedA('20m');

    expect(sendCommand).not.toHaveBeenCalled();
  });
});

describe('the live Band frequency entry uses current synchronous authority', () => {
  it('routes a retained pre-flush submit to the current receiver', () => {
    render();
    typeFrequency('7150000');
    h.state = liveState({ active: 'SUB' } as Partial<ServerState>);

    btn('entry-set')!.click();

    expect(setFreqCalls()).toEqual([['set_freq', { freq: 7150000, receiver: 1 }]]);
  });

  it.each([
    ['current bounds', () => {
      h.caps = liveCaps([{ ...BAND_PLAN[0], start: 30000000, end: 60000000 }]);
    }],
    ['disconnected session', () => {
      h.controlSession = { state: 'disconnected', epoch: 1 };
    }],
    ['provider mismatch', () => {
      h.caps = { ...(h.caps as Capabilities), providerGeneration: 2 };
    }],
  ] as const)('refuses a retained pre-flush submit against %s', (_kind, invalidate) => {
    render();
    typeFrequency('14.200');
    invalidate();

    btn('entry-set')!.click();

    expect(setFreqCalls()).toEqual([]);
  });

  // MOR-6382 P1: 300 MHz sits inside the 30 kHz … 470 MHz envelope but in the
  // gap between this radio's two declared ranges. The entry must reject it
  // up front — nothing sent, draft kept, reason naming the pairs.
  it('refuses a typed frequency in a gap between declared ranges end to end', () => {
    h.caps = liveCaps([
      { ...BAND_PLAN[0], start: 30000, end: 200000000 },
      { start: 400000000, end: 470000000 },
    ]);
    render();
    typeFrequency('300.000');
    flushSync();
    expect(q('[data-testid="band-entry-rejected"]')?.textContent).toContain(
      '0.030 MHz … 200.000 MHz, 400.000 MHz … 470.000 MHz',
    );
    q<HTMLInputElement>('[data-testid="band-entry-input"]')!.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    flushSync();
    expect(setFreqCalls()).toEqual([]);
    expect(setDirectFreqCalls()).toEqual([]);
    expect(q<HTMLInputElement>('[data-testid="band-entry-input"]')!.value).toBe('300.000');
  });

  it.each([
    ['null', () => { h.controlSession = { state: 'disconnected', epoch: 1 }; },
      () => { h.controlSession = { state: 'connected', epoch: 1 }; }],
    ['session', () => { h.controlSession = { state: 'connected', epoch: 2 }; },
      () => { h.controlSession = { state: 'connected', epoch: 1 }; }],
    ['provider', () => {
      h.state = { ...(h.state as ServerState), providerGeneration: 2 };
      h.caps = { ...(h.caps as Capabilities), providerGeneration: 2 };
    }, () => {
      h.state = { ...(h.state as ServerState), providerGeneration: 1 };
      h.caps = { ...(h.caps as Capabilities), providerGeneration: 1 };
    }],
    ['topology', () => {
      h.caps = { ...(h.caps as Capabilities), receivers: 1, vfoScheme: 'single' };
    }, () => {
      h.caps = { ...(h.caps as Capabilities), receivers: 2, vfoScheme: 'main_sub' };
    }],
  ] as const)('keeps draft but revokes stale commands through %s A-B-A', (_kind, toB, toA) => {
    render();
    typeFrequency('7.100');
    const retainedInput = q<HTMLInputElement>('[data-testid="band-entry-input"]')!;
    const retainedSet = btn('entry-set')!;

    toB(); publishAuthority();
    toA(); publishAuthority();
    retainedInput.value = '14.200';
    retainedInput.dispatchEvent(new Event('input', { bubbles: true }));
    retainedSet.click();

    expect(setFreqCalls()).toEqual([]);
    flushSync();
    expect(q<HTMLInputElement>('[data-testid="band-entry-input"]')!.value).toBe('7.100');
    btn('entry-set')!.click();
    expect(setFreqCalls()).toEqual([['set_freq', { freq: 7100000, receiver: 0 }]]);
  });

  it('keeps draft but revokes the old renderer through coalesced structural A-absent-A', () => {
    render();
    typeFrequency('7.100');
    const retainedInput = q<HTMLInputElement>('[data-testid="band-entry-input"]')!;
    const retainedSet = btn('entry-set')!;

    h.caps = liveCaps([]);
    publishAuthority();
    h.caps = liveCaps(BAND_PLAN);
    publishAuthority();
    flushSync();

    const currentInput = q<HTMLInputElement>('[data-testid="band-entry-input"]')!;
    expect(currentInput).not.toBe(retainedInput);
    expect(currentInput.value).toBe('7.100');
    expect(setFreqCalls()).toEqual([]);

    retainedInput.value = '14.200';
    retainedInput.dispatchEvent(new Event('input', { bubbles: true }));
    retainedSet.click();
    expect(currentInput.value).toBe('7.100');
    expect(setFreqCalls()).toEqual([]);

    h.state = liveState({ active: 'SUB' } as Partial<ServerState>);
    btn('entry-set')!.click();
    expect(setFreqCalls()).toEqual([['set_freq', { freq: 7100000, receiver: 1 }]]);
  });
});

/*
 * ── MOR-1425 review round 2 (B1 residual) ──────────────────────────────
 *
 * `tuneFrequency` (the shared per-receiver dispatcher behind BOTH the
 * digit-tuning path and this surface's two absolute sources) used to funnel
 * everything through the unconditional `step()` accumulate path. A hot
 * digit-tuning burst on the active receiver (VfoSurface's wheel/arrow
 * tuning, elsewhere in the composed tree) left a live pending-target window
 * open; a typed frequency entry or a bandless band pick landing inside that
 * window was treated as ANOTHER relative step and accumulated onto the
 * stale pending target instead of landing at the exact value the operator
 * asked for — reproduced live as "5 wheel ticks then typing 7_100_000 →
 * emitted 7_105_000" and "3 ticks then a bandless band select → 3 kHz off".
 * `enterFrequency`/`selectBand`'s bandless fallback now route through
 * `tuneFrequency(..., 'jump')`, which clears the burst and emits the exact
 * target immediately, unpaced (`tuning-accumulator.ts`'s `jump()`).
 *
 * Fake timers: the accumulator's own pacing (`quietWindowMs`/`paceMs`)
 * needs a controllable clock so the burst stays provably HOT for the whole
 * test and a stray late flush can be proven absent, same pattern as
 * `panel-commands.intent.isolated.test.ts`'s MOR-1425 burst tests.
 */
describe('absolute band intents land exactly, unpaced, even mid a hot digit-tuning burst (MOR-1425 review round 2, B1 residual)', () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it('a typed frequency entry (BandSurface) lands EXACTLY, immediately, with no accumulated offset', () => {
    render();
    const vfo = makeVfoHandlers();
    const confirmed = 14250000; // MAIN's confirmed freq (liveState default; MAIN is active)
    // Prime a HOT digit-tuning burst on MAIN: the first gesture is a cold
    // start (emits immediately), the second lands inside the quiet window
    // and is held, paced — exactly the "wheel toward a signal" shape.
    vfo.onMainFreqChange(confirmed + 1_000);
    vfo.onMainFreqChange(confirmed + 1_000);
    expect(setFreqCalls()).toEqual([['set_freq', { freq: confirmed + 1_000, receiver: 0 }]]);

    typeFrequency('7100000');
    btn('entry-set')!.click();
    flushSync();

    // The typed ABSOLUTE target must land EXACTLY and IMMEDIATELY — not
    // folded into the still-hot burst's accumulated target (the
    // 7_105_000-style offset), and not held for the burst's own pace timer.
    expect(setFreqCalls().at(-1)).toEqual(['set_freq', { freq: 7100000, receiver: 0 }]);

    // The jump clears the burst's pending flush — advancing past its pace
    // window must never emit a stray third call.
    vi.advanceTimersByTime(60);
    expect(setFreqCalls()).toHaveLength(2);
  });

  it('a bandless band select lands EXACTLY, immediately, with no accumulated offset', () => {
    render();
    const vfo = makeVfoHandlers();
    const confirmed = 14250000;
    vfo.onMainFreqChange(confirmed + 1_000);
    vfo.onMainFreqChange(confirmed + 1_000);
    expect(setFreqCalls()).toEqual([['set_freq', { freq: confirmed + 1_000, receiver: 0 }]]);

    // 'MW' carries no BSR code (see BAND_PLAN above) — the bandless
    // `set_freq` fallback, the same absolute-default gesture reproduced
    // live as "3 ticks then bandless band select → 3 kHz off".
    btn('choice-MW')!.click();
    flushSync();

    expect(setFreqCalls().at(-1)).toEqual(['set_freq', { freq: 1000000, receiver: 0 }]);

    vi.advanceTimersByTime(60);
    expect(setFreqCalls()).toHaveLength(2);
  });
});

/* ── (d) the wiring's own guard, independent of the surface's ───── */

describe('the wiring refuses a receiver-scoped write with no known active receiver', () => {
  /** `active` unobserved ⇒ `activeReceiver` is `{status:'unknown'}`. The band
   *  group still derives (its gate is `freqRanges`), so the surface renders. */
  const unobservedActive = () => {
    const state = liveState() as unknown as Record<string, unknown>;
    const status = { ...(state.fieldStatus as Record<string, unknown>) };
    delete status.active;
    h.state = { ...state, active: undefined, fieldStatus: status } as unknown as ServerState;
  };

  // MUTATION KILLED: dropping the wiring-side guard. The surface's `disabled`
  // is bypassed here, so only the wiring guard (and the surface's own handler
  // guard, pinned separately in the surface test) can stop the dispatch.
  it('sends nothing when a band pick is fired past the disabled attribute', () => {
    unobservedActive();
    render();
    expect(el('surface')).not.toBeNull();
    expect(btn('choice-20m')!.disabled).toBe(true);
    btn('choice-20m')!.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    expect(sendCommand).not.toHaveBeenCalled();
  });

  it('sends nothing when a typed frequency is fired past the disabled attribute', () => {
    unobservedActive();
    render();
    btn('entry-set')!.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    expect(sendCommand).not.toHaveBeenCalled();
  });
});

/* ── (c) the shipped vocabulary, and no TX authority ────────────── */

describe('the band surface composes the shipped command vocabulary', () => {
  it('composes the shipped band and VFO factories', () => {
    for (const [factory, names] of [
      [makeBandHandlers, ['onBandSelect']],
      [makeVfoHandlers, ['onMainFreqChange', 'onSubFreqChange']],
    ] as const) {
      const handlers = factory() as Record<string, unknown>;
      for (const name of names) expect(typeof handlers[name]).toBe('function');
    }
  });

  // MUTATION KILLED: the surface taking a TX-authority snapshot or growing a
  // key path. The permit it renders is a FACT, already decided by the adapter.
  it('never changes with the App TX authority or the raw transmit bit', () => {
    render();
    const before = el('surface')!.outerHTML;
    txHarness.emitServerSnapshot({ intent: 'transmit', observedPtt: 'on' });
    h.state = liveState({ ptt: true } as Partial<ServerState>);
    publishAuthority();
    flushSync();
    expect(el('surface')!.outerHTML).toBe(before);
  });

  it('mounts and renders the surface without sending a single command', () => {
    render();
    expect(el('surface')).not.toBeNull();
    expect(sendCommand).not.toHaveBeenCalled();
  });
});

/* ── the live permit, end to end through the real adapter ───────── */

describe('the rendered TX permit is the LIVE-frequency answer (7B carry-forward 1/F3)', () => {
  /**
   * THE FAIL-OPEN REGRESSION PIN, end to end. MAIN sits at 7.250 MHz: inside
   * the 40m band-plan band (7.000–7.300) but OUTSIDE the 40m TX segment
   * (7.000–7.200). The band's DEFAULT frequency (7.100) is inside that segment,
   * so a surface reading `defaultHzTxPermit` would print "listed" where the
   * live frequency is outside the listed ranges. MOR-5396: both readouts are
   * information in the catalog's words — the adapter's raw `allowed` /
   * `denied` never reaches the operator.
   */
  it('reads outside the listed ranges at a live frequency outside a narrower TX segment', () => {
    h.state = liveState({ main: { ...slot(7250000), vfoA: slot(7250000), activeSlot: 'A' } } as
      unknown as Partial<ServerState>);
    render();
    expect(el('current-value')!.textContent!.trim()).toBe('40m');
    expect(el('choice-permit-40m')!.textContent).toBe(t('core.band.tx.defaultPermit.label', {
      frequency: '7.100 MHz', status: t('core.band.tx.defaultPermit.status.allowed'),
    }));
    expect(el('tx-value')!.textContent!.trim()).toBe(t('core.band.tx.here.status.denied'));
    expect(el('tx')!.dataset.tx).toBe('denied');
  });

  it('reads inside the listed ranges once the live frequency is inside the segment', () => {
    render();
    expect(el('current-value')!.textContent!.trim()).toBe('20m');
    expect(el('tx-value')!.textContent!.trim()).toBe(t('core.band.tx.here.status.allowed'));
  });
});

/* ── the caveat, end to end through the real adapter's two-permit split
   (fix-round F1) ────────────────────────────────────────────────────── */

describe('a split TX target surfaces the caveat, end to end (fix-round F1)', () => {
  /**
   * THE F1 REGRESSION PIN, end to end. MAIN (the ACTIVE receiver) sits at
   * 14.250 — inside the 20m TX segment, so `band.currentBandTx` (scoped to
   * the active receiver) reads `allowed`. But the TX TARGET is SUB, split to
   * 7.250 — inside the 40m band-plan band but OUTSIDE the 40m TX segment
   * (7.000-7.200) — so the authoritative `view.txPermit` (`tx-capabilities.ts`,
   * keyed off `txTarget.frequencyHz`) reads `denied`. A surface that shows
   * only `band.currentBandTx` renders an unqualified "TX HERE: inside the
   * listed ranges" while the frequency the radio would actually transmit on
   * is outside them. The caveat must be visible (MOR-5396: it is information
   * about the listed ranges, never a permission).
   */
  it('shows TX HERE inside the listed ranges but an outside TX-target caveat under split', () => {
    h.state = liveState({
      split: true,
      sub: { ...slot(7250000), vfoA: slot(7250000), activeSlot: 'A', filter: 1 },
      txTarget: { status: 'known', receiver: 'SUB', slot: 'A', frequencyHz: 7250000 },
    } as unknown as Partial<ServerState>);
    render();
    expect(el('tx-value')!.textContent!.trim()).toBe(t('core.band.tx.here.status.allowed'));
    expect(el('tx-caveat')).not.toBeNull();
    // MOR-1448 review F2/F4: pinned to the FULL rendered caveat text, end to
    // end through the real adapter, not a loose substring. A loose
    // `.toContain(...)` check would keep passing even if the sentence itself
    // regressed to contract-speak or a raw-enum interpolation — the composed
    // text below is the actual honest-wording contract: `out-of-band` names
    // the TRANSMIT frequency (SUB's 7.250, not the displayed MAIN/20m
    // frequency) as the one outside the listed ranges, and the caveat says
    // so plainly without claiming a permission.
    expect(el('tx-caveat')!.textContent).toBe(t('core.band.tx.caveat.denied', {
      reason: t('core.band.tx.reason.outOfBand'),
    }));
  });
});

/* ── the face decides whether the key PRINTS the permit ─────────── */

describe('the layout decides whether the band key prints its permit', () => {
  /** The three bands `BAND_PLAN` declares, in its own order. */
  const NAMES = BAND_PLAN[0]!.bands.map((choice) => choice.name);

  interface Key {
    readonly name: string;
    readonly text: string;
    readonly ariaLabel: string;
    readonly permit: string | null;
    readonly defaultPermit: string | undefined;
  }

  /** Mounts the single composition, reads every band key, and unmounts —
   *  so one test can compare two renders without leaving a live tree behind
   *  for the `afterEach` teardown assertions. */
  function readKeys(props: Parameters<typeof render>[0]): {
    keys: Key[]; permitElements: number;
  } {
    render(props);
    const permitElements =
      target.querySelectorAll('[data-testid^="band-choice-permit-"]').length;
    const keys = NAMES.map((name): Key => {
      const button = btn(`choice-${name}`)!;
      expect(button).not.toBeNull();
      return {
        name,
        text: button.textContent ?? '',
        ariaLabel: button.getAttribute('aria-label') ?? '',
        permit: el(`choice-permit-${name}`)?.textContent ?? null,
        defaultPermit: button.dataset.defaultPermit,
      };
    });
    unmount(component!);
    component = null;
    return { keys, permitElements };
  }

  // MUTATION KILLED: a default that suppresses the caption. Every caller in
  // the tree omits this prop, so the default is what they all render.
  it('prints a caption on every key when the prop is omitted', () => {
    const { keys, permitElements } = readKeys({});
    expect(permitElements).toBe(NAMES.length);
    for (const key of keys) {
      expect(key.permit).not.toBeNull();
      expect(key.permit).not.toBe('');
      expect(key.text).toBe(`${key.name}${key.permit}`);
      expect(key.ariaLabel).toBe(`${key.name} — ${key.permit}`);
    }
  });

  // MUTATION KILLED: the prop left unthreaded by the wiring, which leaves the
  // caption printed; and a suppression that takes the FACT away with the
  // print — the accessible name and `data-default-permit` still carry it.
  it('prints none with bandPermitCaption={false}, keeping every name and permit attribute', () => {
    const printed = readKeys({}).keys;
    const { keys, permitElements } = readKeys({ bandPermitCaption: false });
    expect(permitElements).toBe(0);
    expect(keys).toHaveLength(printed.length);
    for (const [index, key] of keys.entries()) {
      const before = printed[index]!;
      expect(key.permit).toBeNull();
      expect(key.text).toBe(key.name);
      expect(key.ariaLabel).toBe(before.ariaLabel);
      expect(key.defaultPermit).toBe(before.defaultPermit);
    }
  });
});

/* ── the HAM / Broadcast tabs as a placeable instrument (MOR-7260) ─ */

describe('the band tabs can be placed in any hosted layout (MOR-7260)', () => {
  const ALL_PRESETS = [...BROADCAST_LW_MW_BANDS, ...BROADCAST_SW_BANDS];
  const PRESET_NAMES = ALL_PRESETS.map(({ name }) => name);
  const BROADCAST = t('core.band.tab.broadcast');

  interface ProfileBands {
    modes: string[];
    freqRanges: { start: number; end: number; bands: { name: string; start: number; end: number; default: number }[] }[];
  }

  function useProfile({ modes, freqRanges }: ProfileBands): void {
    h.caps = { ...liveCaps(freqRanges), modes } as Capabilities;
  }

  function place(bandPlaces: string[]): { bandPlaces: string[] } {
    target = document.createElement('div');
    document.body.appendChild(target);
    const props = proxy({ bandPlaces }) as { bandPlaces: string[] };
    component = mount(HostedRadioLayoutFixture, { target, props });
    flushSync();
    return props;
  }

  const copy = (name: string) => q<HTMLElement>(`[data-band-place="${name}"]`)!;
  const texts = (root: HTMLElement, selector: string) =>
    [...root.querySelectorAll<HTMLElement>(selector)].map((node) => node.textContent?.trim());
  const keys = (name: string) => texts(copy(name), '.grid button');
  const tab = (name: string, label: string) =>
    [...copy(name).querySelectorAll<HTMLButtonElement>('.band-tab')]
      .find((node) => node.textContent?.trim() === label);
  const key = (name: string, label: string) =>
    [...copy(name).querySelectorAll<HTMLButtonElement>('.grid button')]
      .find((node) => node.textContent?.trim() === label)!;
  const openBroadcast = (name: string) => { tab(name, BROADCAST)!.click(); flushSync(); };

  const VHF: ProfileBands = {
    modes: ['USB', 'AM', 'FM'],
    freqRanges: [{ start: 144e6, end: 148e6, bands: [{ name: '2m', start: 144e6, end: 148e6, default: 145e6 }] }],
  };
  /** What the server publishes for these radios, and the presets each can receive. */
  const RADIOS: [string, ProfileBands, string[]][] = [
    ['IC-7300', ic7300Caps as unknown as ProfileBands, PRESET_NAMES],
    ['FTX-1', ftx1Caps as unknown as ProfileBands, PRESET_NAMES],
    ['G7250', g7250Caps as unknown as ProfileBands, PRESET_NAMES.filter((name) => name !== 'LW')],
    ['a VHF-only radio', VHF, []],
  ];

  it.each(RADIOS)('offers the bands and presets %s can receive, in every copy', (_name, profile, expected) => {
    useProfile(profile);
    place(['first', 'second']);
    for (const name of ['first', 'second']) {
      expect(keys(name)).toEqual(profile.freqRanges.flatMap(({ bands }) => (bands ?? []).map((band) => band.name)));
      expect(texts(copy(name), '.band-tab')).toEqual(expected.length > 0 ? ['HAM', BROADCAST] : ['HAM']);
      if (expected.length === 0) continue;
      openBroadcast(name);
      expect(keys(name)).toEqual(expected);
    }
    expect(sendCommand).not.toHaveBeenCalled();
  });

  it('follows the declared facts of an unfamiliar radio', () => {
    useProfile({
      modes: ['USB', 'AM', 'X-DIGITAL'],
      freqRanges: [
        { start: 5_000_000, end: 8_000_000, bands: [{ name: 'q1', start: 7e6, end: 7.2e6, default: 7.1e6 }] },
        { start: 25_000_000, end: 27_000_000, bands: [] },
      ],
    });
    place(['only']);
    expect(keys('only')).toEqual(['q1']);
    openBroadcast('only');
    // 4.9 MHz lies below the first range, 9.5-21.5 MHz in the gap.
    expect(keys('only')).toEqual(['49m', '41m', '11m']);
  });

  it('offers no AM preset to a radio without AM', () => {
    useProfile({ modes: ['USB', 'FM'], freqRanges: BAND_PLAN as ProfileBands['freqRanges'] });
    place(['only']);
    expect(texts(copy('only'), '.band-tab')).toEqual(['HAM']);
  });

  it.each([['MAIN', 0], ['SUB', 1]] as const)(
    'one press in one of two copies tunes the active receiver %s once', (active, receiver) => {
      h.state = liveState({ active } as Partial<ServerState>);
      place(['first', 'second']);
      openBroadcast('second');
      // The other copy keeps its own tab.
      expect(keys('first')).toEqual(['40m', '20m', 'MW']);
      key('second', '49m').click();
      flushSync();
      expect(vi.mocked(sendCommand).mock.calls).toEqual([
        ['set_freq', { freq: 6_000_000, receiver }],
        ['set_mode', { mode: 'AM', filter: 1, receiver }],
      ]);
      vi.mocked(sendCommand).mockClear();
      key('first', '20m').click();
      flushSync();
      expect(vi.mocked(sendCommand).mock.calls).toEqual([
        ['set_band', { band: 5, ...(receiver === 0 ? {} : { receiver }) }],
      ]);
    },
  );

  it('turns both tabs off and says why while the active receiver is unconfirmed', () => {
    const state = liveState() as unknown as Record<string, unknown>;
    const fieldStatus = { ...(state.fieldStatus as Record<string, unknown>) };
    delete fieldStatus.active;
    h.state = { ...state, active: undefined, fieldStatus };
    place(['only']);
    expect(key('only', '20m').disabled).toBe(true);
    openBroadcast('only');
    const preset = key('only', '49m');
    expect(preset.disabled).toBe(true);
    expect(preset.title).toBe(t('core.band.entry.reason.receiverUnconfirmed'));
    preset.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    expect(sendCommand).not.toHaveBeenCalled();
  });

  it('adding, moving or removing a copy sends nothing and keeps the open tab', () => {
    const props = place(['first', 'second']);
    openBroadcast('second');
    for (const places of [['second', 'first'], ['third', 'second', 'first'], ['second']]) {
      props.bandPlaces = places;
      flushSync();
      expect(keys('second')).toContain('49m');
    }
    expect(sendCommand).not.toHaveBeenCalled();
  });

  it('gives every copy its own ids', () => {
    place(['first', 'second']);
    const ids = [...target.querySelectorAll('[id]')].map((node) => node.id);
    expect(new Set(ids).size).toBe(ids.length);
    for (const name of ['first', 'second']) {
      const described = [...copy(name).querySelectorAll('.grid button')]
        .map((node) => node.getAttribute('aria-describedby')!);
      expect(described).toHaveLength(3);
      for (const id of described) expect(copy(name).querySelector(`[id="${id}"]`)).not.toBeNull();
    }
  });
});

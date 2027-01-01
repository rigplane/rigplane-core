/**
 * Component-level authority tests for SpectrumToolbar.svelte.
 * Mounts the real component and proves that confirmed radio truth comes only
 * from the merged spectrum selector while actions use the bound scope family.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { resetBandPlanRegionForTests } from '$lib/stores/band-plan-region.svelte';
import { createRawSnippet, mount, unmount, flushSync, tick } from 'svelte';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import type { ScopeSpanControl } from '$lib/runtime/scope-controller.svelte';
import bandPlanGoldens from './fixtures/band-plan-responses.json';

// ── Hoisted authority/intent harnesses ─────────────────────────────────────

const runtimeHarness = vi.hoisted(() => ({
  runtime: {
    state: Object.freeze({ identity: 'toolbar-state' }),
    caps: Object.freeze({ identity: 'toolbar-capabilities' }),
    scope: { spanControl: { spanHz: 100000 as number | null, step: vi.fn() } satisfies ScopeSpanControl },
  },
}));

const authorityHarness = vi.hoisted(() => {
  const harness = {
    current: null as any,
    toSpectrumAuthority: vi.fn(() => harness.current),
  };
  return harness;
});

const binderHarness = vi.hoisted(() => {
  const scopeControls = Object.freeze({
    onModeChange: vi.fn(),
    onEdgeChange: vi.fn(),
    onSpanChange: vi.fn(),
    onSpeedChange: vi.fn(),
    onHoldChange: vi.fn(),
    onRefChange: vi.fn(),
    onDualChange: vi.fn(),
    onReceiverChange: vi.fn(),
    onDuringTxChange: vi.fn(),
    onCenterTypeChange: vi.fn(),
    onVbwChange: vi.fn(),
    onRbwChange: vi.fn(),
  });
  const unrelated = Object.freeze({
    agc: Object.freeze({ call: vi.fn() }),
    antenna: Object.freeze({ call: vi.fn() }),
    audioRouting: Object.freeze({ call: vi.fn() }),
    band: Object.freeze({ call: vi.fn() }),
    cw: Object.freeze({ call: vi.fn() }),
    dsp: Object.freeze({ call: vi.fn() }),
    filter: Object.freeze({ call: vi.fn() }),
    mode: Object.freeze({ call: vi.fn() }),
    rfFrontEnd: Object.freeze({ call: vi.fn() }),
    ritXit: Object.freeze({ call: vi.fn() }),
    rxAudio: Object.freeze({ call: vi.fn() }),
    scan: Object.freeze({ call: vi.fn() }),
    tx: Object.freeze({ call: vi.fn() }),
    vfo: Object.freeze({ call: vi.fn() }),
    vox: Object.freeze({ call: vi.fn() }),
  });
  const bound = Object.freeze({ ...unrelated, scopeControls });
  return {
    scopeControls,
    unrelated,
    bound,
    bindSemanticSurfaceHandlers: vi.fn(() => bound),
  };
});

const capabilityHarness = vi.hoisted(() => ({ scope: true, dual: true }));

// These legacy seams remain mocked as alarms. The exact-base component uses
// them, producing causal RED; the final component must never import/call them.
const radioStoreAlarm = vi.hoisted(() => ({
  current: {
    scopeControls: {
      mode: 0, edge: 1, span: 3, speed: 1, hold: false,
      refDb: 0, dual: false, receiver: 0,
    },
  } as any,
}));
const sendCommandAlarm = vi.hoisted(() => vi.fn());

vi.mock('$lib/runtime/frontend-runtime', () => ({ runtime: runtimeHarness.runtime }));

vi.mock('$lib/runtime/adapters/scope-adapter', () => ({
  toSpectrumAuthority: authorityHarness.toSpectrumAuthority,
}));

vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  bindSemanticSurfaceHandlers: binderHarness.bindSemanticSurfaceHandlers,
}));

vi.mock('$lib/stores/radio.svelte', () => ({
  radio: radioStoreAlarm,
  getRadioState: vi.fn(() => null),
  patchActiveReceiver: vi.fn(),
  patchRadioState: vi.fn(),
}));

vi.mock('$lib/transport/ws-client', () => ({ sendCommand: sendCommandAlarm }));

vi.mock('$lib/stores/capabilities.svelte', () => ({
  hasCapability: vi.fn((name: string) => name === 'scope' && capabilityHarness.scope),
  hasDualReceiver: vi.fn(() => capabilityHarness.dual),
}));

const tuningHarness = vi.hoisted(() => {
  const state = { autoStep: false };
  return {
    state,
    adjustTuningStep: vi.fn(),
    setAutoStep: vi.fn((on: boolean) => { state.autoStep = on; }),
    isAutoStep: vi.fn(() => state.autoStep),
  };
});

vi.mock('$lib/stores/tuning.svelte', () => ({
  getTuningStep: vi.fn(() => 1000),
  adjustTuningStep: tuningHarness.adjustTuningStep,
  isAutoStep: tuningHarness.isAutoStep,
  setAutoStep: tuningHarness.setAutoStep,
  formatStep: vi.fn(() => '1.0k'),
}));

vi.mock('../ScopeSettingsPopover.svelte', () => ({ default: vi.fn() }));

globalThis.fetch = vi.fn(() =>
  Promise.resolve({ ok: false, json: () => Promise.resolve({}) } as Response),
);
const fetchMock = vi.mocked(globalThis.fetch);

import SpectrumToolbar from '../SpectrumToolbar.svelte';
import HostedToolbarWithScopeSurface from './support/HostedToolbarWithScopeSurface.svelte';
import { topologyFixtures, withScopeControls } from '../../../semantic/fixtures/topologies';
import * as stackedTraceStore from '$lib/stores/stacked-trace.svelte';
import { getLocale, setLocale, t } from '$lib/i18n';
import ruRU from '$lib/i18n/locales/ru-RU.json' with { type: 'json' };

// ── Fact and mount helpers ─────────────────────────────────────────────────

type Field<T> = {
  reading: { status: 'known'; value: T } | { status: 'unknown' };
  availability: { structural: boolean; operational: boolean };
};

function field<T>(value: T, options: {
  known?: boolean; structural?: boolean; operational?: boolean;
} = {}): Field<T> {
  const { known = true, structural = true, operational = true } = options;
  return Object.freeze({
    reading: known ? Object.freeze({ status: 'known' as const, value })
      : Object.freeze({ status: 'unknown' as const }),
    availability: Object.freeze({ structural, operational }),
  });
}

function scopeFacts(overrides: Record<string, unknown> = {}) {
  return Object.freeze({
    mode: field(0),
    edge: field(1),
    span: field(3),
    speed: field(1),
    hold: field(false),
    refDb: field(0),
    // MOR-3694: the IC-705/IC-7300 declared REF range the adapter now
    // derives from capabilities; `null` overrides exercise fail-closed.
    refRange: Object.freeze({ min: -20, max: 20 }),
    dual: field(false),
    receiver: field(0),
    duringTx: field(false),
    centerType: field(0),
    vbwNarrow: field(false),
    rbw: field(0),
    ...overrides,
  });
}

function authority(overrides: Record<string, unknown> = {}) {
  return Object.freeze({
    providerGeneration: 17,
    receiver: 0,
    frequencyHz: 14_200_000,
    mode: 'USB',
    filter: 'FIL1',
    filterWidthHz: 2700,
    filterShape: 1,
    ifShiftHz: 0,
    pbtInnerHz: 0,
    pbtOuterHz: 0,
    dataMode: 0,
    rule: null,
    scopeControls: scopeFacts(),
    digest: 'toolbar-authority',
    ...overrides,
  });
}

let components: ReturnType<typeof mount>[] = [];

function mountToolbar(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(SpectrumToolbar, {
    target,
    props: {
      enableAvg: true,
      enablePeakHold: true,
      brtLevel: 0,
      colorScheme: 'classic',
      fullscreen: false,
      showBandPlan: true,
      hiddenLayers: [],
      showEiBi: false,
      ...props,
    },
  });
  flushSync();
  components.push(component);
  return target;
}

function buttons(root: HTMLElement) {
  return Array.from(root.querySelectorAll<HTMLButtonElement>('button'));
}

function button(root: HTMLElement, text: string) {
  return buttons(root).find((item) => item.textContent?.trim() === text);
}

function scopeSpies() {
  return Object.entries(binderHarness.scopeControls)
    .filter(([, value]) => typeof value === 'function') as [string, ReturnType<typeof vi.fn>][];
}

function expectOnlyScopeCall(name: string, ...args: unknown[]) {
  for (const [candidate, spy] of scopeSpies()) {
    if (candidate === name) expect(spy).toHaveBeenCalledTimes(1);
    else expect(spy).not.toHaveBeenCalled();
  }
  expect((binderHarness.scopeControls as any)[name]).toHaveBeenCalledWith(...args);
  for (const family of Object.values(binderHarness.unrelated)) expect(family.call).not.toHaveBeenCalled();
  expect(sendCommandAlarm).not.toHaveBeenCalled();
}

function clearIntentSpies() {
  for (const [, spy] of scopeSpies()) spy.mockClear();
  for (const family of Object.values(binderHarness.unrelated)) family.call.mockClear();
  sendCommandAlarm.mockClear();
}

beforeEach(() => {
  runtimeHarness.runtime.scope.spanControl.spanHz = 100000;
  components = [];
  localStorage.clear();
  vi.clearAllMocks();
  fetchMock.mockImplementation(() =>
    Promise.resolve({ ok: false, json: () => Promise.resolve({}) } as Response),
  );
  tuningHarness.state.autoStep = false;
  capabilityHarness.scope = true;
  capabilityHarness.dual = true;
  authorityHarness.current = authority();
  radioStoreAlarm.current = {
    scopeControls: {
      mode: 0, edge: 1, span: 3, speed: 1, hold: false,
      refDb: 0, dual: false, receiver: 0,
    },
  };
});

afterEach(() => {
  components.forEach((component) => unmount(component));
  document.body.innerHTML = '';
  localStorage.clear();
  resetBandPlanRegionForTests();
});

// ── Canonical selector and one-time binder ─────────────────────────────────

describe('canonical spectrum authority and binding', () => {
  it('projects exactly runtime state/caps and binds the broad facade once per mount', () => {
    const target = mountToolbar();
    expect(target.querySelector('.spectrum-toolbar')).not.toBeNull();
    expect(authorityHarness.toSpectrumAuthority).toHaveBeenCalledWith(
      runtimeHarness.runtime.state,
      runtimeHarness.runtime.caps,
    );
    expect(binderHarness.bindSemanticSurfaceHandlers).toHaveBeenCalledTimes(1);
    expect(sendCommandAlarm).not.toHaveBeenCalled();
  });

  it('keeps VIEW reachable and every fact control neutral when the selector rejects the epoch/topology', () => {
    authorityHarness.current = null;
    const onScopeDemandChange = vi.fn();
    const target = mountToolbar({ onScopeDemandChange });
    const view = buttons(target).find((item) => item.textContent?.trim().startsWith('VIEW'))!;
    expect(view).toBeDefined();
    view.click();
    flushSync();
    expect(onScopeDemandChange).toHaveBeenCalledWith(false);
    for (const label of ['CTR', 'FIX', 'S-C', 'S-F', 'HOLD', 'DUAL']) {
      expect(button(target, label)?.disabled).toBe(true);
      expect(button(target, label)?.classList.contains('active')).toBe(false);
    }
    // MOR-2658: the unread receiver button is EMPTY (never '—') and inert.
    const receiver = buttons(target).find((item) => item.title === 'Choose which receiver the scope displays')!;
    expect(receiver.textContent).toBe('');
    expect(receiver.disabled).toBe(true);
    for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
  });
});

// ── Exactly one matching intent ────────────────────────────────────────────

describe('scope-control intents', () => {
  it.each([
    ['CTR', 0], ['FIX', 1], ['S-C', 2], ['S-F', 3],
  ] as const)('routes mode %s through one mode intent', (label, value) => {
    const target = mountToolbar();
    button(target, label)!.click();
    flushSync();
    expectOnlyScopeCall('onModeChange', value);
  });

  it.each([1, 2, 3, 4])('routes edge %i through one edge intent', (value) => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ mode: field(1), edge: field(value) }) });
    const target = mountToolbar();
    button(target, String(value))!.click();
    flushSync();
    expectOnlyScopeCall('onEdgeChange', value);
  });

  it('routes span down/up through exactly one clamped intent', () => {
    const target = mountToolbar();
    const spanTitle = 'Change the width of the displayed frequency range';
    buttons(target).find((item) => item.title === spanTitle && item.textContent === '◀')!.click();
    flushSync();
    expectOnlyScopeCall('onSpanChange', -1);
    clearIntentSpies();
    buttons(target).find((item) => item.title === spanTitle && item.textContent === '▶')!.click();
    flushSync();
    expectOnlyScopeCall('onSpanChange', 1);
  });

  // MOR-4392 (coordinator ruling 2026-11-10): on Icom span is a CENTER-mode
  // setting — in a fixed-edges mode (FIX/S-F) the window is wire-owned and a
  // SPAN step writes nothing, so the keys render DISABLED (never silently
  // inert) while the granted width stays on display.
  it.each([1, 3])('shows SPAN disabled in scope mode %i (fixed edges), width still displayed', (mode) => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ mode: field(mode) }) });
    const target = mountToolbar();
    const spanTitle = 'Change the width of the displayed frequency range';
    const keys = ['◀', 'SPAN', '▶']
      .map((text) => buttons(target).find((item) => item.title === spanTitle && item.textContent?.includes(text))!);
    for (const key of keys) expect(key.disabled).toBe(true);
    expect(keys[1]!.textContent).toContain('±50k');
    for (const key of keys) { key.click(); flushSync(); }
    for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
  });

  it('routes speed down/up through exactly one clamped intent', () => {
    const target = mountToolbar();
    const speedTitle = 'How fast the radio redraws the scope';
    buttons(target).find((item) => item.title === speedTitle && item.textContent === '◀')!.click();
    flushSync();
    expectOnlyScopeCall('onSpeedChange', 2);
    clearIntentSpies();
    buttons(target).find((item) => item.title === speedTitle && item.textContent === '▶')!.click();
    flushSync();
    expectOnlyScopeCall('onSpeedChange', 0);
  });

  it('routes hold, dual and receiver toggles through their matching family members', () => {
    const target = mountToolbar();
    button(target, 'HOLD')!.click();
    flushSync();
    expectOnlyScopeCall('onHoldChange', true);
    clearIntentSpies();
    button(target, 'DUAL')!.click();
    flushSync();
    expectOnlyScopeCall('onDualChange', true);
    clearIntentSpies();
    button(target, 'MAIN')!.click();
    flushSync();
    expectOnlyScopeCall('onReceiverChange', 1);
  });

  it('routes desktop and mobile REF minus/plus/reset with no default', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(5) }) });
    const target = mountToolbar();
    const desktop = Array.from(target.querySelectorAll<HTMLElement>('.toolbar-group.hide-mobile'))
      .find((group) => group.querySelector('.toolbar-label')?.textContent?.trim() === 'REF')!;
    const desktopButtons = Array.from(desktop.querySelectorAll<HTMLButtonElement>('button'));
    desktopButtons[0].click();
    flushSync();
    expectOnlyScopeCall('onRefChange', 0);
    clearIntentSpies();
    desktopButtons[1].click();
    flushSync();
    expectOnlyScopeCall('onRefChange', 10);
    clearIntentSpies();

    target.querySelector<HTMLButtonElement>('[aria-label="Display settings"]')!.click();
    flushSync();
    target.querySelector<HTMLButtonElement>('[aria-label="Decrease reference"]')!.click();
    flushSync();
    expectOnlyScopeCall('onRefChange', 0);
    clearIntentSpies();
    target.querySelector<HTMLButtonElement>('[aria-label="Increase reference"]')!.click();
    flushSync();
    expectOnlyScopeCall('onRefChange', 10);
    clearIntentSpies();
    target.querySelector<HTMLButtonElement>('[aria-label="Reset reference"]')!.click();
    flushSync();
    expectOnlyScopeCall('onRefChange', 0);
  });

  /** The desktop REF group's [−, +] buttons, in DOM order. */
  function desktopRefButtons(root: HTMLElement): HTMLButtonElement[] {
    const group = Array.from(root.querySelectorAll<HTMLElement>('.toolbar-group.hide-mobile'))
      .find((item) => item.querySelector('.toolbar-label')?.textContent?.trim() === 'REF')!;
    return Array.from(group.querySelectorAll<HTMLButtonElement>('button'));
  }

  it('snaps REF onto the 5 dB grid from an off-grid readback (MOR-3694)', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(-4) }) });
    const target = mountToolbar();
    const [minus, plus] = desktopRefButtons(target);
    minus.click();
    flushSync();
    expectOnlyScopeCall('onRefChange', -5);
    clearIntentSpies();
    plus.click();
    flushSync();
    expectOnlyScopeCall('onRefChange', 0);
  });

  it('steps REF from a half-dB readback instead of refusing it', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(-4.5) }) });
    const target = mountToolbar();
    const [minus, plus] = desktopRefButtons(target);
    expect(minus.disabled).toBe(false);
    minus.click();
    flushSync();
    expectOnlyScopeCall('onRefChange', -5);
    clearIntentSpies();
    plus.click();
    flushSync();
    expectOnlyScopeCall('onRefChange', 0);
  });

  it('clamps REF at the declared range ends, never dispatching beyond them', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(20) }) });
    const target = mountToolbar();
    const [, plus] = desktopRefButtons(target);
    plus.click();
    flushSync();
    expectOnlyScopeCall('onRefChange', 20);
    clearIntentSpies();
    authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(-20) }) });
    const floorTarget = mountToolbar();
    const [minus] = desktopRefButtons(floorTarget);
    minus.click();
    flushSync();
    expectOnlyScopeCall('onRefChange', -20);
  });

  it('fails closed: no declared range disables REF minus/plus/reset with no dispatch', () => {
    authorityHarness.current = authority({
      scopeControls: scopeFacts({ refDb: field(0), refRange: null }),
    });
    const target = mountToolbar();
    const [minus, plus] = desktopRefButtons(target);
    expect(minus.disabled).toBe(true);
    expect(plus.disabled).toBe(true);
    // A bypassed click on the disabled key must still dispatch nothing.
    minus.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    plus.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
    target.querySelector<HTMLButtonElement>('[aria-label="Display settings"]')!.click();
    flushSync();
    const reset = target.querySelector<HTMLButtonElement>('[aria-label="Reset reference"]')!;
    expect(reset.disabled).toBe(true);
    reset.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    expect(binderHarness.scopeControls.onRefChange).not.toHaveBeenCalled();
  });

  it('renders an out-of-declared-range readback (-22) as unread: empty value, disabled keys', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(-22) }) });
    const target = mountToolbar();
    const group = Array.from(target.querySelectorAll<HTMLElement>('.toolbar-group.hide-mobile'))
      .find((item) => item.querySelector('.toolbar-label')?.textContent?.trim() === 'REF')!;
    const [minus] = Array.from(group.querySelectorAll<HTMLButtonElement>('button'));
    expect(minus.disabled).toBe(true);
    expect(group.querySelector('.toolbar-value')!.textContent).toBe('');
    minus.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
  });

  // MOR-4605: while AUTO is on, REF is the waterfall's offset from the
  // tracked floor — a client-side step (never a scope intent), live even
  // with the radio REF unread. The offset leaves through the bindable
  // autoFloorRef prop; the panel feeds it to the waterfall renderer only.
  describe('AUTO on: REF steps the client-side waterfall offset', () => {
    /** The desktop REF or waterfall offset cluster, including the AUTO key. */
    function desktopRefCluster(root: HTMLElement, autoFloor: boolean) {
      const label = autoFloor ? t('core.scope.more.waterfallOffset') : 'REF';
      const group = Array.from(root.querySelectorAll<HTMLElement>('.toolbar-group.hide-mobile'))
        .find((item) => item.querySelector('.toolbar-label')?.textContent?.trim() === label)!;
      return {
        minus: group.querySelectorAll<HTMLButtonElement>('button')[0]!,
        plus: group.querySelectorAll<HTMLButtonElement>('button')[1]!,
        auto: group.querySelector<HTMLButtonElement>('[data-testid="scope-auto-floor-toggle"]')!,
        value: group.querySelector('.toolbar-value')!,
      };
    }

    it('steps minus/plus/reset on the bindable offset and never dispatches onRefChange', () => {
      authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(5) }) });
      const target = mountToolbar({ autoFloor: true, autoFloorRef: 0 });
      const cluster = desktopRefCluster(target, true);
      // The slot shows the OFFSET (0), not the radio readback (+5).
      expect(cluster.value.textContent).toBe('0');
      cluster.plus.click();
      flushSync();
      expect(cluster.value.textContent).toBe('+5');
      cluster.minus.click();
      flushSync();
      expect(cluster.value.textContent).toBe('0');
      cluster.plus.click();
      cluster.plus.click();
      flushSync();
      expect(cluster.value.textContent).toBe('+10');
      for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
      expect(sendCommandAlarm).not.toHaveBeenCalled();

      target.querySelector<HTMLButtonElement>('[aria-label="Display settings"]')!.click();
      flushSync();
      target.querySelector<HTMLButtonElement>('[aria-label="Reset reference"]')!.click();
      flushSync();
      expect(cluster.value.textContent).toBe('0');
      for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
    });

    it('clamps the offset to the ±30 dB display range BRT uses', () => {
      authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(5) }) });
      const target = mountToolbar({ autoFloor: true, autoFloorRef: 25 });
      const cluster = desktopRefCluster(target, true);
      cluster.plus.click();
      flushSync();
      expect(cluster.value.textContent).toBe('+30');
      cluster.plus.click();
      flushSync();
      expect(cluster.value.textContent).toBe('+30');
      for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
    });

    it('stays live with the radio REF unread: no range, offset still steps', () => {
      authorityHarness.current = authority({
        scopeControls: scopeFacts({ refDb: field(0, { known: false }), refRange: null }),
      });
      const target = mountToolbar({ autoFloor: true, autoFloorRef: 0 });
      const cluster = desktopRefCluster(target, true);
      expect(cluster.minus.disabled).toBe(false);
      expect(cluster.plus.disabled).toBe(false);
      expect(cluster.value.textContent).toBe('0');
      cluster.plus.click();
      flushSync();
      expect(cluster.value.textContent).toBe('+5');
      for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
    });

    it('turning AUTO off returns REF to the radio readback and the radio intent', () => {
      authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(5) }) });
      const target = mountToolbar({ autoFloor: true, autoFloorRef: 10 });
      desktopRefCluster(target, true).auto.click();
      flushSync();
      const cluster = desktopRefCluster(target, false);
      expect(cluster.auto.getAttribute('aria-pressed')).toBe('false');
      expect(cluster.value.textContent).toBe('+5');
      cluster.plus.click();
      flushSync();
      expectOnlyScopeCall('onRefChange', 10);
    });
  });
});

// ── Exact known domains and fail-closed fields ─────────────────────────────

describe('known-value rendering', () => {
  it.each([
    [0, 'CTR'], [1, 'FIX'], [2, 'S-C'], [3, 'S-F'],
  ] as const)('renders exact mode %i as %s', (value, label) => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ mode: field(value) }) });
    const target = mountToolbar();
    expect(button(target, label)?.classList.contains('active')).toBe(true);
  });

  it.each([
    [5000, '±2.5k'], [10000, '±5k'], [20000, '±10k'], [50000, '±25k'],
    [100000, '±50k'], [200000, '±100k'], [500000, '±250k'], [1000000, '±500k'],
  ] as const)('renders granted span %i label %s', (value, label) => {
    runtimeHarness.runtime.scope.spanControl.spanHz = value;
    authorityHarness.current = authority({ scopeControls: scopeFacts({ mode: field(0), span: field(value) }) });
    const target = mountToolbar();
    expect(target.textContent).toContain(label);
  });

  it.each([[0, 'FST'], [1, 'MID'], [2, 'SLO']] as const)(
    'renders exact speed %i label %s', (value, label) => {
      authorityHarness.current = authority({ scopeControls: scopeFacts({ speed: field(value) }) });
      const target = mountToolbar();
      expect(target.textContent).toContain(label);
    },
  );

  it.each([-20, -1, 0, 1, 20])('renders exact reference %i', (value) => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(value) }) });
    const target = mountToolbar();
    expect(target.textContent).toContain(value > 0 ? `+${value}` : String(value));
  });

  it('renders a half-dB reference readback verbatim (MOR-3694)', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(-4.5) }) });
    const target = mountToolbar();
    expect(target.textContent).toContain('-4.5');
  });

  it('renders exact edge, hold, dual and physical MAIN/SUB values', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({
      mode: field(1), edge: field(4), hold: field(true), dual: field(true), receiver: field(1),
    }) });
    const target = mountToolbar();
    expect(button(target, '4')?.classList.contains('active')).toBe(true);
    expect(button(target, 'HOLD')?.classList.contains('active')).toBe(true);
    expect(button(target, 'DUAL')?.classList.contains('active')).toBe(true);
    expect(button(target, 'SUB')).toBeDefined();
  });
});

type FieldCase = Readonly<{
  name: string;
  valid: unknown;
  invalid: unknown;
  base?: Record<string, unknown>;
  find: (root: HTMLElement) => HTMLButtonElement | undefined;
}>;

const failClosedCases: readonly FieldCase[] = [
  { name: 'mode', valid: 0, invalid: 4, find: (root) => button(root, 'CTR') },
  { name: 'edge', valid: 1, invalid: 0, base: { mode: field(1) }, find: (root) => button(root, '1') },
  { name: 'speed', valid: 1, invalid: 3,
    find: (root) => buttons(root).find((item) => item.title === 'How fast the radio redraws the scope' && item.textContent === '◀') },
  { name: 'hold', valid: false, invalid: 0, find: (root) => button(root, 'HOLD') },
  { name: 'refDb', valid: 0, invalid: 21,
    find: (root) => Array.from(root.querySelectorAll<HTMLElement>('.toolbar-group.hide-mobile'))
      .find((group) => group.querySelector('.toolbar-label')?.textContent?.trim() === 'REF')
      ?.querySelector<HTMLButtonElement>('button') ?? undefined },
  { name: 'dual', valid: false, invalid: 0, find: (root) => button(root, 'DUAL') },
  { name: 'receiver', valid: 0, invalid: 2,
    find: (root) => buttons(root).find((item) => item.title === 'Choose which receiver the scope displays') },
];

describe('fail-closed field handling', () => {
  for (const testCase of failClosedCases) {
    it.each([
      ['unknown', { known: false }],
      ['structural false', { structural: false }],
      ['operational false', { operational: false }],
      ['invalid value', {}],
    ] as const)(`${testCase.name}: %s is neutral, disabled and zero-shot`, (_label, flags) => {
      const value = _label === 'invalid value' ? testCase.invalid : testCase.valid;
      authorityHarness.current = authority({ scopeControls: scopeFacts({
        ...testCase.base,
        [testCase.name]: field(value, flags),
      }) });
      const target = mountToolbar();
      const control = testCase.find(target);
      expect(control).toBeDefined();
      expect(control?.disabled).toBe(true);
      expect(control?.classList.contains('active')).toBe(false);
      control?.click();
      flushSync();
      for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
      expect(sendCommandAlarm).not.toHaveBeenCalled();
    });
  }

  // MOR-2565 (owner ruling 2026-09-21): an unread mode keeps SPAN in its
  // slot, unlit and inert (the fixture's span is read — the unread MODE
  // alone must unlight it); EDGE keeps the old hide contract; no CTR guess.
  it('unknown mode keeps SPAN in place unlit and inert, hides EDGE, never fabricates CTR', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ mode: field(0, { known: false }) }) });
    const target = mountToolbar();
    expect(button(target, 'CTR')?.classList.contains('active')).toBe(false);
    const spanTitle = 'Change the width of the displayed frequency range';
    const spanDown = buttons(target).find((item) => item.title === spanTitle && item.textContent === '◀')!;
    expect(spanDown).toBeDefined();
    expect(spanDown.disabled).toBe(true);
    expect(target.textContent).toContain('SPAN');
    // MOR-2565 review: the unread-mode SPAN value is EMPTY (reserved width),
    // never the forbidden '—' placeholder.
    const spanValue = buttons(target).find((item) => item.title === spanTitle && item.textContent?.includes('SPAN'))!
      .querySelector('.toolbar-value')!;
    expect(spanValue.textContent).toBe('');
    expect(target.textContent).not.toContain('±25k'); // the read value stays dark
    expect(target.textContent).not.toContain('EDGE');
  });
});

// ── Unread speed/REF/receiver (MOR-2658) ───────────────────────────────────
// An unread value renders EMPTY in its reserved slot — never '—', and never
// a unit ('SWR'-style word or REF sign) without its number. Known values
// render exactly as before.

describe('unread speed, REF and receiver (MOR-2658)', () => {
  function speedValue(root: HTMLElement) {
    return buttons(root).find((item) => item.title === 'How fast the radio redraws the scope' && item.querySelector('.toolbar-value'))!
      .querySelector('.toolbar-value')!;
  }

  function desktopRefValue(root: HTMLElement) {
    return Array.from(root.querySelectorAll<HTMLElement>('.toolbar-group.hide-mobile'))
      .find((group) => group.querySelector('.toolbar-label')?.textContent?.trim() === 'REF')!
      .querySelector('.toolbar-value')!;
  }

  function gearRefValue(root: HTMLElement) {
    return Array.from(root.querySelectorAll<HTMLElement>('.display-gear-popover .gear-row'))
      .find((row) => row.querySelector('.gear-label')?.textContent?.trim() === 'REF')!
      .querySelector('.gear-value')!;
  }

  it('renders an unread speed as an empty reserved slot, never a dash', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ speed: field(1, { known: false }) }) });
    const target = mountToolbar();
    expect(speedValue(target).textContent).toBe('');
    expect(speedValue(target).className).toContain('toolbar-value');
    expect(target.textContent).not.toContain('—');
  });

  it('renders a known speed exactly as before', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ speed: field(2) }) });
    const target = mountToolbar();
    expect(speedValue(target).textContent).toBe('SLO');
  });

  it('renders an unread REF as an empty reserved slot on desktop and mobile, never a dash', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(0, { known: false }) }) });
    const target = mountToolbar();
    expect(desktopRefValue(target).textContent).toBe('');
    target.querySelector<HTMLButtonElement>('[aria-label="Display settings"]')!.click();
    flushSync();
    expect(gearRefValue(target).textContent).toBe('');
    expect(target.textContent).not.toContain('—');
  });

  it('renders known REF values exactly as before, on desktop and mobile', () => {
    for (const value of [-20, 0, 20]) {
      authorityHarness.current = authority({ scopeControls: scopeFacts({ refDb: field(value) }) });
      const target = mountToolbar();
      const expected = value > 0 ? `+${value}` : String(value);
      expect(desktopRefValue(target).textContent).toBe(expected);
      target.querySelector<HTMLButtonElement>('[aria-label="Display settings"]')!.click();
      flushSync();
      expect(gearRefValue(target).textContent).toBe(expected);
      unmount(components.pop()!);
      target.remove();
    }
  });

  it('renders an unread receiver as an empty button, never a dash', () => {
    authorityHarness.current = authority({ scopeControls: scopeFacts({ receiver: field(0, { known: false }) }) });
    const target = mountToolbar();
    const receiverButton = buttons(target).find((item) => item.title === 'Choose which receiver the scope displays')!;
    expect(receiverButton.textContent).toBe('');
    expect(receiverButton.disabled).toBe(true);
    expect(target.textContent).not.toContain('—');
  });

  it('renders known receivers exactly as before', () => {
    for (const [value, label] of [[0, 'MAIN'], [1, 'SUB']] as const) {
      authorityHarness.current = authority({ scopeControls: scopeFacts({ receiver: field(value) }) });
      const target = mountToolbar();
      expect(buttons(target).find((item) => item.title === 'Choose which receiver the scope displays')!.textContent).toBe(label);
      unmount(components.pop()!);
      target.remove();
    }
  });

  it('reserves every unread slot structurally: the value boxes outlive their values', () => {
    const source = readFileSync(resolve('src/components/spectrum/SpectrumToolbar.svelte'), 'utf8');
    for (const rule of ['.ref-value {', '.receiver-value {']) {
      expect(source, `${rule} keeps its reserved box`).toContain(rule);
    }
    const refRule = source.match(/\.ref-value \{([^}]*)\}/)?.[1] ?? '';
    expect(refRule).toContain('min-width:');
    const receiverRule = source.match(/\.receiver-value \{([^}]*)\}/)?.[1] ?? '';
    expect(receiverRule).toContain('min-width:');
    const stepRule = source.match(/\.step-control \.toolbar-value \{([^}]*)\}/)?.[1] ?? '';
    expect(stepRule).toContain('min-width:');
  });
});

// ── Structural/local preservation ──────────────────────────────────────────

describe('structural and browser-local behavior', () => {
  it('hides physical SUB controls for a normal one-receiver topology', () => {
    capabilityHarness.dual = false;
    authorityHarness.current = authority({ scopeControls: scopeFacts({
      dual: field(false, { structural: false }),
      receiver: field(0, { structural: false }),
    }) });
    const target = mountToolbar();
    expect(button(target, 'DUAL')).toBeUndefined();
    expect(button(target, 'MAIN')).toBeUndefined();
    expect(button(target, 'SUB')).toBeUndefined();
    expect(binderHarness.scopeControls.onReceiverChange).not.toHaveBeenCalled();
  });

  it('keeps hideSourceControls and hideScopeControls contracts exact', () => {
    const sourceHidden = mountToolbar({ hideSourceControls: true });
    expect(button(sourceHidden, 'DUAL')).toBeUndefined();
    expect(button(sourceHidden, 'MAIN')).toBeUndefined();
    unmount(components.pop()!);
    sourceHidden.remove();

    const factsHidden = mountToolbar({ hideScopeControls: true });
    for (const label of ['CTR', 'FIX', 'S-C', 'S-F', 'HOLD', 'DUAL', 'MAIN']) {
      expect(button(factsHidden, label)).toBeUndefined();
    }
    expect(factsHidden.querySelector('.toolbar-group-c')).toBeNull();
    expect(factsHidden.querySelector('.settings-group')).toBeNull();
    for (const label of ['AVG', 'PEAK', 'BANDS']) expect(button(factsHidden, label)).toBeDefined();
    expect(buttons(factsHidden).some((item) => item.textContent?.trim().startsWith('VIEW'))).toBe(true);
    expect(factsHidden.querySelector('.toolbar-select')).not.toBeNull();
    expect(factsHidden.querySelector('.icon-btn')).not.toBeNull();
  });

  it('keeps tuning, AVG, PEAK, BRT, color and fullscreen browser-local', () => {
    const target = mountToolbar();
    buttons(target).find((item) => item.title === 'Frequency change per click or key' && item.textContent === '▶')!.click();
    button(target, 'AVG')!.click();
    button(target, 'PEAK')!.click();
    button(target, 'BANDS')!.click();
    const brtGroup = Array.from(target.querySelectorAll<HTMLElement>('.toolbar-group.hide-mobile'))
      .find((group) => group.querySelector('.toolbar-label')?.textContent?.trim() === 'BRT')!;
    brtGroup.querySelector<HTMLButtonElement>('button')!.click();
    target.querySelector<HTMLSelectElement>('.toolbar-select')!.value = 'thermal';
    target.querySelector<HTMLButtonElement>('.icon-btn')!.click();
    flushSync();
    expect(tuningHarness.adjustTuningStep).toHaveBeenCalledWith('up');
    for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
    expect(sendCommandAlarm).not.toHaveBeenCalled();
  });

  it('exposes the waterfall smoothing toggle, default ON and browser-local (MOR-4383)', () => {
    const target = mountToolbar({ enableSmooth: true });
    const smooth = button(target, 'SMTH')!;
    const lit = () => smooth.getAttribute('aria-pressed') === 'true' || smooth.classList.contains('active');
    expect(lit()).toBe(true);
    smooth.click();
    flushSync();
    expect(lit()).toBe(false);
    smooth.click();
    flushSync();
    expect(lit()).toBe(true);
    for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
    expect(sendCommandAlarm).not.toHaveBeenCalled();
  });

  it('exposes the AUTO waterfall noise-floor toggle beside REF, default OFF and browser-local (MOR-4605)', () => {
    const target = mountToolbar({ autoFloor: false });
    const auto = target.querySelector<HTMLButtonElement>('[data-testid="scope-auto-floor-toggle"]')!;
    expect(auto).not.toBeNull();
    // It sits in the REF cluster, after the REF stepper.
    const refGroup = auto.closest('.toolbar-group')!;
    const label = () => refGroup.querySelector('.toolbar-label')!.textContent?.trim();
    expect(label()).toBe('REF');
    const lit = () => auto.getAttribute('aria-pressed') === 'true' || auto.classList.contains('active');
    expect(lit()).toBe(false);
    auto.click();
    flushSync();
    expect(lit()).toBe(true);
    expect(label()).toBe('Waterfall offset');
    auto.click();
    flushSync();
    expect(lit()).toBe(false);
    expect(label()).toBe('REF');
    for (const [, spy] of scopeSpies()) expect(spy).not.toHaveBeenCalled();
    expect(sendCommandAlarm).not.toHaveBeenCalled();
  });

  it('unmounts cleanly', () => {
    const target = mountToolbar();
    const component = components.pop()!;
    unmount(component);
    expect(target.querySelector('.spectrum-toolbar')).toBeNull();
  });
});

describe('band-plan credential-free HTTP', () => {
  it('omits retired credentials from GETs and the existing config POST', async () => {
    fetchMock.mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith('/layers')) {
        return {
          ok: true,
          json: async () => bandPlanGoldens.layers,
        } as Response;
      }
      if (url.endsWith('/config') && init?.method === 'POST') {
        return { ok: true, json: async () => bandPlanGoldens.configPost['IARU-R1'] } as Response;
      }
      if (url.endsWith('/config')) {
        return {
          ok: true,
          json: async () => bandPlanGoldens.config.US,
        } as Response;
      }
      throw new Error(`unexpected fetch ${url}`);
    });
    localStorage.setItem('rigplane-auth-token', 'read-token');
    const target = mountToolbar();

    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/band-plan/layers', {
      headers: {},
    });
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/band-plan/config', {
      headers: {},
    });

    localStorage.setItem('rigplane-auth-token', 'write-token');
    await tick();
    await vi.waitFor(() => {
      expect(target.querySelector<HTMLButtonElement>('.layer-toggle-btn')).not.toBeNull();
    });
    target.querySelector<HTMLButtonElement>('.layer-toggle-btn')!.click();
    flushSync();
    const regionOneButton = Array.from(target.querySelectorAll<HTMLButtonElement>('.region-btn'))
      .find((item) => item.textContent?.trim() === 'IARU-R1');
    expect(regionOneButton).toBeDefined();
    regionOneButton!.click();

    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith('/api/v1/band-plan/config', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ region: 'IARU-R1' }),
      });
    });
  });
});

// ── Auto-step toggle (MOR-1486) ─────────────────────────────────────────────
//
// Prior to this ticket, `_autoStep` could only ever be re-enabled by wiping
// browser storage — there was no control that called `setAutoStep(true)`.
// The 'A' badge was a passive 9px glyph with no click handler. This suite
// pins the fix: the badge is now a real, keyboard-accessible toggle button
// (`aria-pressed` + a title in both states) that flips the store, and a
// manual step change (STEP click) still disables auto-step exactly as
// before — the toggle only restores the way *back*.
describe('auto-step toggle (MOR-1486)', () => {
  // The step toggle is the only AUTO key with this class; the MOR-4605
  // waterfall AUTO floor key beside REF shares the 'AUTO' label.
  function autoToggle(root: HTMLElement) {
    return root.querySelector<HTMLButtonElement>('.auto-step-toggle') ?? undefined;
  }

  it('renders as a real button with aria-pressed, reflecting the store', () => {
    tuningHarness.state.autoStep = true;
    const target = mountToolbar();
    const toggle = autoToggle(target);
    expect(toggle).toBeDefined();
    expect(toggle?.tagName).toBe('BUTTON');
    expect(toggle?.getAttribute('aria-pressed')).toBe('true');
    expect(toggle?.classList.contains('active')).toBe(true);
  });

  it('reflects the off state with aria-pressed=false and no active class', () => {
    tuningHarness.state.autoStep = false;
    const target = mountToolbar();
    const toggle = autoToggle(target);
    expect(toggle?.getAttribute('aria-pressed')).toBe('false');
    expect(toggle?.classList.contains('active')).toBe(false);
  });

  it('clicking the toggle calls setAutoStep with the flipped value', () => {
    tuningHarness.state.autoStep = false;
    const target = mountToolbar();
    autoToggle(target)!.click();
    flushSync();
    expect(tuningHarness.setAutoStep).toHaveBeenCalledTimes(1);
    expect(tuningHarness.setAutoStep).toHaveBeenCalledWith(true);
  });

  it('clicking an already-on toggle disables it (round trip)', () => {
    tuningHarness.state.autoStep = true;
    const target = mountToolbar();
    autoToggle(target)!.click();
    flushSync();
    expect(tuningHarness.setAutoStep).toHaveBeenCalledWith(false);
  });

  it('carries a non-empty title in both states, distinct from one another', () => {
    tuningHarness.state.autoStep = true;
    const onTarget = mountToolbar();
    const onTitle = autoToggle(onTarget)?.title;
    expect(onTitle).toBeTruthy();

    tuningHarness.state.autoStep = false;
    const offTarget = mountToolbar();
    const offTitle = autoToggle(offTarget)?.title;
    expect(offTitle).toBeTruthy();

    expect(onTitle).not.toBe(offTitle);
  });

  it('a manual STEP click still disables auto-step (unaffected by the new toggle)', () => {
    const target = mountToolbar();
    buttons(target).find((item) => item.title === 'Frequency change per click or key' && item.textContent === '▶')!.click();
    flushSync();
    expect(tuningHarness.adjustTuningStep).toHaveBeenCalledWith('up');
    // adjustTuningStep is the store's own internal responsibility for
    // disabling auto-step (covered by tuning.isolated.test.ts) — the
    // toolbar itself never calls setAutoStep(false) directly from a step
    // click, only from the toggle.
    expect(tuningHarness.setAutoStep).not.toHaveBeenCalled();
  });

  it('exists whether auto-step is on or off — not gated on the badge condition removed by this ticket', () => {
    tuningHarness.state.autoStep = false;
    const target = mountToolbar();
    expect(autoToggle(target)).toBeDefined();
  });
});

// ── AUTO toggle gate: hideAutoStepToggle (MOR-1486 ruling B) ────────────────
//
// The toggle re-enables mode-follow, which only keeps doing anything once
// the active layout drives `applyModeDefault()` on subsequent mode changes.
// `MobileRadioLayout` has no such driver (see MOR-1509) and passes
// `hideAutoStepToggle={true}`; `RadioLayout` owns the driver and omits the
// prop. This is deliberately a structural prop, not a skin-name check — the
// toolbar itself has no idea which layout mounted it.
describe('hideAutoStepToggle gate (MOR-1486 ruling B)', () => {
  // The step toggle is the only AUTO key with this class; the MOR-4605
  // waterfall AUTO floor key beside REF shares the 'AUTO' label.
  function autoToggle(root: HTMLElement) {
    return root.querySelector<HTMLButtonElement>('.auto-step-toggle') ?? undefined;
  }

  it('shows the toggle by default (prop omitted)', () => {
    const target = mountToolbar();
    expect(autoToggle(target)).toBeDefined();
  });

  it('shows the toggle when hideAutoStepToggle is explicitly false', () => {
    const target = mountToolbar({ hideAutoStepToggle: false });
    expect(autoToggle(target)).toBeDefined();
  });

  it('hides the toggle when hideAutoStepToggle is true, regardless of store state', () => {
    tuningHarness.state.autoStep = true;
    const onTarget = mountToolbar({ hideAutoStepToggle: true });
    expect(autoToggle(onTarget)).toBeUndefined();

    tuningHarness.state.autoStep = false;
    const offTarget = mountToolbar({ hideAutoStepToggle: true });
    expect(autoToggle(offTarget)).toBeUndefined();
  });

  it('does not affect the manual STEP control when hidden', () => {
    const target = mountToolbar({ hideAutoStepToggle: true });
    const stepControl = buttons(target).find(
      (item) => item.title === 'Frequency change per click or key Click to step up, right-click to step down'
    );
    expect(stepControl).toBeDefined();
  });
});

// ── Static boundary and freeze proof ───────────────────────────────────────

describe('source and enforcement boundary', () => {
  const sourcePath = resolve(process.cwd(), 'src/components/spectrum/SpectrumToolbar.svelte');
  const popoverPath = resolve(process.cwd(), 'src/components/spectrum/ScopeSettingsPopover.svelte');
  const pluginPath = resolve(process.cwd(), 'scripts/radio-authority-eslint-plugin.mjs');
  const contractPath = resolve(process.cwd(), '../docs/internals/ui-radio-control-contract.toml');

  it('has exactly one selector/binder path and no legacy or pending-value authority', () => {
    const source = readFileSync(sourcePath, 'utf8');
    expect(source).toContain('toSpectrumAuthority(runtime.state, runtime.caps)');
    expect(source.match(/bindSemanticSurfaceHandlers\(\)/g)).toHaveLength(1);
    expect(source).toContain('bindSemanticSurfaceHandlers().scopeControls');
    expect(source).not.toMatch(/stores\/radio\.svelte|sendCommand|isFieldAvailable/);
    expect(source).not.toMatch(/localStorage|\bACK\b|\bresult\b|\bpending\b/);
    expect(source).not.toContain('document.body.dataset.scopeAuthority');
    expect(source).not.toMatch(/\.agc\b|\.antenna\b|\.audioRouting\b|\.band\b|\.cw\b|\.dsp\b|\.filter\b|\.mode\b|\.rfFrontEnd\b|\.ritXit\b|\.rxAudio\b|\.scan\b|\.tx\b|\.vfo\b|\.vox\b/);
  });

  it('removes the Toolbar, A07 and A15 presentation/writer exceptions', () => {
    const plugin = readFileSync(pluginPath, 'utf8');
    const contract = readFileSync(contractPath, 'utf8');
    expect(plugin).not.toContain("  'src/components/spectrum/SpectrumToolbar.svelte',");
    expect(contract).not.toContain('  { path = "src/components/spectrum/SpectrumToolbar.svelte", count = 1, owner = "MOR-1409" },');
    for (const path of [
      'src/components-v2/layout/VfoHeader.svelte',
      'src/components/spectrum/ScopeSettingsPopover.svelte',
      'src/lib/media/media-session.ts',
    ]) {
      expect(plugin).not.toContain(`  '${path}',`);
      expect(contract).not.toContain(`  { path = "${path}", count = 1, owner = "MOR-1409" },`);
    }
    // MOR-1409 A15 emptied the presentation-authority exception set: StatusBar
    // lost its `getFrequency` edge and EiBiBrowser's row had been stale since
    // A05b. This assertion previously pinned those two rows as still PRESENT —
    // the A07-era statement that only the Toolbar row had been removed. The
    // ledger is now empty, so the same intent is expressed as absence.
    expect(plugin).not.toContain("  'src/components-v2/layout/StatusBar.svelte',");
    expect(plugin).not.toContain("  'src/components/spectrum/EiBiBrowser.svelte',");
    expect(plugin).toContain('const LEGACY_PRESENTATION_AUTHORITY = new Set([]);');
    expect(contract).not.toContain('  { path = "src/components-v2/layout/StatusBar.svelte", count = 1, owner = "MOR-1409" },');
    expect(contract).not.toContain('  { path = "src/components/spectrum/EiBiBrowser.svelte", count = 1, owner = "MOR-1409" },');
  });

  it('keeps the selector boundaries', () => {
    const popover = readFileSync(popoverPath, 'utf8');
    expect(popover).toContain('toSpectrumAuthority(runtime.state, runtime.caps)');
    expect(popover).toContain('bindSemanticSurfaceHandlers().scopeControls');
    expect(popover).not.toMatch(/stores\/radio\.svelte|sendCommand|\?\? false/);
  });
});


describe('semantic scope host (MOR-2358)', () => {
  const scopeControls = createRawSnippet(() => ({ render: () => '<div data-testid="semantic-scope-probe">Semantic scope</div>' }));
  it.each([
    [true, true, true, true], [false, true, true, false],
    [true, false, true, false], [true, true, false, false],
  ])('scope=%s, suppression=%s, snippet=%s gates host=%s', (scope, hidden, snippet, hosted) => {
    capabilityHarness.scope = scope;
    const target = mountToolbar({ hideScopeControls: hidden, scopeControls: snippet ? scopeControls : undefined });
    expect(target.querySelectorAll('[data-testid="semantic-scope-probe"]')).toHaveLength(hosted ? 1 : 0);
    expect(target.querySelector('.semantic-scope-controls-host') !== null).toBe(hosted);
  });

  // MOR-2545 PR2 retarget / PR3 re-retarget: the HOSTED toolbar renders
  // ONLY the semantic host, the status seat and fullscreen — every other
  // control lives in the row tail or the More payload, both handed to the
  // semantic row through the snippet; the legacy radio subtree stays
  // suppressed exactly as before.
  it('keeps the hosted toolbar to the semantic host · status · fullscreen and suppresses the legacy radio subtree', () => {
    const target = mountToolbar({ hideScopeControls: true, scopeControls });
    expect(target.querySelectorAll('.semantic-scope-controls-host')).toHaveLength(1);
    for (const label of ['CTR', 'FIX', 'S-C', 'S-F', 'HOLD', 'DUAL', 'MAIN', 'BANDS', 'STEP']) expect(button(target, label)).toBeUndefined();
    expect(target.querySelector('.settings-group')).toBeNull();
    expect(target.querySelector('.toolbar-group-d')).toBeNull();
    expect(target.querySelector('.toolbar-separator')).toBeNull();
    for (const label of ['AUTO', 'AVG', 'PEAK', 'BRT']) expect(button(target, label)).toBeUndefined();
    expect(buttons(target).some((item) => item.textContent?.trim().startsWith('VIEW'))).toBe(false);
    expect(target.querySelector('.toolbar-select')).toBeNull();
    expect(target.querySelector('.icon-btn')).not.toBeNull();
    const step = buttons(target).find((item) => item.title === 'Increase tuning step');
    expect(step).toBeUndefined(); // STEP moved into the row-tail payload
    expect(sendCommandAlarm).not.toHaveBeenCalled();
  });
});

describe('hosted one row + More screen group (MOR-2545 PR2)', () => {
  const TOOLBAR_SOURCE = readFileSync('src/components/spectrum/SpectrumToolbar.svelte', 'utf8')
    .replace(/<!--[\s\S]*?-->/g, '');

  /** Captures the payload the toolbar hands to the hosted snippet. */
  let capturedPayload: unknown[] = [];
  const payloadProbe = createRawSnippet((...args: unknown[]) => ({
    render: () => { capturedPayload = args; return '<div data-testid="semantic-scope-probe"></div>'; },
  }));

  it('renders the radio-held host, the status seat and fullscreen in ONE row container', () => {
    const target = mountToolbar({ hideScopeControls: true, scopeControls: payloadProbe });
    const row = target.querySelector<HTMLElement>('.spectrum-toolbar')!;
    expect(row).not.toBeNull();
    expect(row.classList.contains('hosted')).toBe(true);
    expect(row.querySelector('.semantic-scope-controls-host [data-testid="semantic-scope-probe"]')).not.toBeNull();
    expect(row.querySelector('.icon-btn')).not.toBeNull();
    // The radio-held keys and the toolbar keys share the one container: no
    // second row element splits them.
    expect(target.querySelectorAll('.spectrum-toolbar')).toHaveLength(1);
  });

  it('hands the screen group AND the row tail to the semantic row as the snippet payload — neither is in the closed DOM', () => {
    capturedPayload = [];
    const target = mountToolbar({ hideScopeControls: true, scopeControls: payloadProbe });
    // Svelte passes snippet arguments as getters: five slots, the first
    // reading back `undefined` (the untouched allowBare slot), then the
    // renderable screen group and the renderable row tail, then the untouched
    // moreAsSheet slot and the REF offset (MOR-4605) — undefined while AUTO is off.
    expect(capturedPayload.length).toBe(5);
    expect((capturedPayload[0] as () => unknown)()).toBeUndefined();
    expect(typeof (capturedPayload[1] as () => unknown)()).toBe('function');
    expect(typeof (capturedPayload[2] as () => unknown)()).toBe('function');
    expect((capturedPayload[3] as () => unknown)()).toBeUndefined();
    expect((capturedPayload[4] as () => unknown)()).toBeUndefined();
    // The closed row itself carries none of the screen-only controls.
    for (const label of ['AUTO', 'AVG', 'PEAK', 'BRT', 'BANDS']) expect(button(target, label)).toBeUndefined();
  });

  // The payload's content is the toolbar's own `screenGroup`/`rowTail`
  // snippets — source-pinned here (the same instrument this file's "source
  // and enforcement boundary" block uses), because a raw stub cannot render
  // a real snippet. PR3's e2e spec opens the real panel end-to-end.
  it('builds the screen group and the row tail from the SAME handlers and state as the unhosted row', () => {
    expect(TOOLBAR_SOURCE).toMatch(/\{#snippet screenGroup\(closeMore\?: Parameters<MoreScreenSnippet>\[0\], waterfallOffset\?: Parameters<MoreScreenSnippet>\[1\]\)\}/);
    expect(TOOLBAR_SOURCE).toMatch(/\{#snippet rowTail\(\)\}/);
    // BRT and STEP share their handlers with the other toolbar presentations.
    for (const [expr, count] of [
      ['() => (enableAvg = !enableAvg)', 2],
      ['() => (enablePeakHold = !enablePeakHold)', 2],
      ['() => (enableSmooth = !enableSmooth)', 3],
      ['{@render avgPeakKeys()}', 1],
      ['() => onScopeDemandChange(!scopeDemandOn)', 2],
      ['onclick={() => (brtLevel = clampBrt(brtLevel, -5))}', 3],
      ['onclick={() => (brtLevel = clampBrt(brtLevel, 5))}', 3],
      ['onclick={toggleAutoStep}', 1],
      ['onclick={cycleStep}', 6],
      ['onclick={cycleStepDown}', 3],
      ['onchange={() => toggleLayer(layer.layer)}', 1],
      ['onclick={() => toggleLayer(layer.layer)}', 1],
    ] as const) {
      expect(TOOLBAR_SOURCE.split(expr).length - 1, expr).toBe(count);
    }
    expect(TOOLBAR_SOURCE).toMatch(/data-testid="scope-more-step"/);
    expect(TOOLBAR_SOURCE).toMatch(/data-testid="scope-more-layers"/);
    expect(TOOLBAR_SOURCE).toMatch(/data-testid="toolbar-row-step"/);
    expect(TOOLBAR_SOURCE).toMatch(/data-testid="toolbar-quick-keys"/);
  });

  it('keeps the MOR-1486 AUTO gate inside the screen group', () => {
    // MOR-2545 PR3: the unhosted step group now lives in the toolbar's
    // `{:else}` branch, where `hosted` is false by construction — the gate
    // no longer needs (and no longer carries) the `!hosted` term.
    expect(TOOLBAR_SOURCE).toMatch(/\{#if !hideAutoStepToggle\}/);
    expect(TOOLBAR_SOURCE.split('{#if !hideAutoStepToggle}').length - 1).toBe(2);
  });

  // PR #3598 report item 7: opening EiBi from the More panel must close the
  // panel, as the old layer dropdown closed itself. Source-pinned here (a
  // raw stub cannot render the real snippet); the composed click-through
  // lives in RadioLayout.audio-fft.component.test.ts.
  it('hands the screen group a close callback and the EiBi entry calls it', () => {
    expect(TOOLBAR_SOURCE).toMatch(/\{#snippet screenGroup\(closeMore\?: Parameters<MoreScreenSnippet>\[0\], waterfallOffset\?: Parameters<MoreScreenSnippet>\[1\]\)\}/);
    expect(TOOLBAR_SOURCE).toMatch(/onclick=\{\(\) => \{ showEiBi = true; closeMore\?\.\(\); \}\}/);
  });

  // MOR-2545 round 4: the STEP band is whatever the row sheet's OWN step
  // band is — the toolbar's More copy must appear at exactly the width the
  // sheet hides the row's STEP at, or the control exists twice or not at
  // all around the boundary. The derivation lives in scope-capsule.css;
  // the geometry e2e in tests/e2e/i18n/desktop-geometry.spec.ts verifies
  // the bands in a real browser.
  it('moves STEP into More at the SAME band the row sheet hides the row STEP', () => {
    const cssRaw = readFileSync('src/components/spectrum/scope-capsule.css', 'utf8');
    const stepBand = cssRaw.match(
      /@container scope-controls \(max-width: (\d+)px\) \{\s*\/\* No `.scope-more-overflow` copy here: STEP's[\s\S]*?\[data-overflow='step'\] \{ display: none; \}/,
    );
    expect(stepBand, 'the sheet carries a step band').not.toBeNull();
    expect(TOOLBAR_SOURCE).toMatch(new RegExp(
      `@container scope-controls \\(max-width: ${stepBand![1]}px\\) \\{`,
    ));
    expect(TOOLBAR_SOURCE).toMatch(/\.toolbar-step-copy \{ display: flex; \}/);
    expect(TOOLBAR_SOURCE).not.toMatch(/spectrum-toolbar-row/);
    // BANDS, MORE and fullscreen never join the overflow set; only the
    // quick keys and STEP do (both from the row tail).
    expect(TOOLBAR_SOURCE).not.toMatch(/data-overflow="(?!step|quick)[a-z]+"/);
  });

  // MOR-2545 round 4 (owner style B): the hosted toolbar carries the
  // family's own anchor classes so the Standard-face command family's
  // selectors reach the row on sdr-test too (its layout root has
  // `.sdr-test`, not `.standard-face`). Scoped to `hosted` — the only mode
  // that renders the semantic row.
  it('the hosted root carries the family anchors for sdr-test', () => {
    expect(TOOLBAR_SOURCE).toMatch(/class:standard-face=\{hosted\}/);
    expect(TOOLBAR_SOURCE).toMatch(/class:desktop-control-face=\{hosted\}/);
  });

  // MOR-2545 PR3: no bezel `toolbar-btn` in the row tail / screen group;
  // the capsule sheet carries no bezel chrome, no literal colour (MOR-977).
  it('the row tail and the More screen group use only capsule classes, never toolbar-btn', () => {
    const snippetBody = (name: string) => {
      const open = TOOLBAR_SOURCE.indexOf(`{#snippet ${name}(`);
      expect(open, name).toBeGreaterThanOrEqual(0);
      const close = TOOLBAR_SOURCE.indexOf('{/snippet}', open);
      expect(close, name).toBeGreaterThan(open);
      return TOOLBAR_SOURCE.slice(open, close);
    };
    for (const name of ['rowTail', 'screenGroup']) {
      expect(snippetBody(name)).not.toContain('toolbar-btn');
      expect(snippetBody(name)).not.toContain('toolbar-label');
      expect(snippetBody(name)).not.toContain('toolbar-value');
    }
  });

  it('the row sheet is geometry-only, family-fed and token-only', () => {
    const cssRaw = readFileSync('src/components/spectrum/scope-capsule.css', 'utf8');
    // Comments may NAME the banned properties; the rules may not carry them.
    const css = cssRaw.replace(/\/\*[\s\S]*?\*\//g, '');
    // MOR-977: no literal colours — only var() token references.
    expect(css.match(/#[0-9a-fA-F]{3,8}\b/)).toBeNull();
    expect(css.match(/(?:^|[^a-z-])(?:rgb|hsl)a?\(/i)).toBeNull();
    // The capsule look must not come back: no teal color-mix wash, no
    // segment frame or divider on the keys, no per-state key colours.
    expect(css).not.toContain('color-mix');
    expect(css).not.toContain('.scope-capsule > .scope-flat-key');
    expect(css).not.toContain("[data-lit='true']");
    // The only box-shadow is the family's --hw-* surface, on the two
    // non-button wrappers (the stepper span, the palette select).
    const shadows = css.match(/box-shadow:[^;}]+/g) ?? [];
    expect(shadows).toHaveLength(1);
    expect(shadows[0]).toContain('var(--hw-shadow-top)');
    // The only background gradients are that same family surface.
    const gradients = css.match(/linear-gradient\(/g) ?? [];
    expect(gradients).toHaveLength(1);
    // One band set: the FIRST band exists and the hide order is pinned
    // exactly by the mutation-killer describe below.
    expect(css).toMatch(/@container scope-controls \(max-width: 761px\)/);
  });

  // PR3 round 2 (finding 8) / round 4: the round-1 pins were substring
  // matches that stayed green under real mutations. These pins assert
  // EXACT structures.
  describe('the row sheet pins (mutation-killing)', () => {
    const cssRaw = readFileSync('src/components/spectrum/scope-capsule.css', 'utf8');
    // Comments may name colours; the rules may not carry literals.
    const css = cssRaw.replace(/\/\*[\s\S]*?\*\//g, '');

    // MUTATION KILLED: "the family leaks to unhosted mounts again" (round-5
    // verifier defect: the desktop-v2/sdr-test standalone audio_fft
    // surfaces picked up raised keys, 4421 px off base) — the flat-key
    // exclusion must be HOSTED-ONLY, in exactly this conditional form, in
    // every list. A bare `.scope-flat-key` (global exclusion) hides the
    // hosted row's family; a bare admission is the leak itself.
    it('the family reaches ONLY hosted flat keys: the exclusion is hosted-conditional', () => {
      const strip = (s: string) => s.replace(/\/\*[\s\S]*?\*\//g, '');
      const HOSTED_ONLY = '.scope-flat-key:not(.spectrum-toolbar.hosted *)';
      const bezel = strip(readFileSync('src/components-v2/controls/control-button.css', 'utf8'));
      const skin = strip(readFileSync('src/skins/desktop-v2/semantic-controls.css', 'utf8'));
      expect(bezel.split(HOSTED_ONLY).length - 1).toBe(13);
      expect(skin.split(HOSTED_ONLY).length - 1).toBe(3);
      // With the conditional tokens removed, the flat-key name must be gone
      // from both sheets entirely — this is the pin that fails if the
      // exclusion is dropped globally again (the round-4 defect).
      expect(bezel.split(HOSTED_ONLY).join('')).not.toContain('.scope-flat-key');
      expect(skin.split(HOSTED_ONLY).join('')).not.toContain('.scope-flat-key');
      expect((bezel.match(/\.scope-step-key/g) ?? []).length).toBe(13);
      expect((skin.match(/\.scope-step-key/g) ?? []).length).toBe(3);
      // The MAIN exclusion list, verbatim (round-2 finding 8: substring
      // pins let 12 other lists satisfy them).
      expect(bezel).toContain(
        '):not(.panel-header, .drag-handle, .passband-resize-zone, .band-segment, '
        + `${HOSTED_ONLY}, .scope-step-key)`,
      );
    });

    // MUTATION KILLED: "a band literal drifts or two bands swap" — each
    // band is asserted against ITS key (basis: the round-4 MEASURED item
    // widths — full row 753.3, quick group 71.8, MAIN|SUB 72.8, HOLD 37.6,
    // REF 116.2, SPAN 122.6, STEP 135.4, ja MORE 56.0; +8 px safety — see
    // the derivation comment in scope-capsule.css).
    it('every overflow band matches its key and the measured derivation', () => {
      const bands: Record<string, number> = {
        quick: 761, receiver: 686, hold: 609, ref: 567, span: 447, step: 320, mode: 186,
      };
      for (const [key, px] of Object.entries(bands)) {
        const block = css.match(new RegExp(
          `@container scope-controls \\(max-width: ${px}px\\) \\{([\\s\\S]*?)\\n\\}`, ),
        );
        expect(block, `band ${px}px exists`).not.toBeNull();
        expect(block![1], `band ${px}px hides ${key}`).toContain(`[data-overflow='${key}'] { display: none; }`);
      }
      // Swaps are caught twice over: a band block may hide exactly ONE key.
      const hides = [...css.matchAll(/\[data-overflow='(quick|receiver|hold|ref|span|step|mode)'\] \{ display: none; \}/g)]
        .map((m) => m[1]);
      expect(hides).toEqual(['quick', 'receiver', 'hold', 'ref', 'span', 'step', 'mode']);
    });

    // Round 4: the two :where()-base colour resets — the family's idle
    // token must win over the components' scoped colours, and nothing
    // else may colour the keys from this sheet.
    it('the two idle-colour resets point at the family idle token', () => {
      expect(css).toContain(
        '.spectrum-toolbar.hosted button.scope-flat-key {\n  color: var(--v2-text-subdued);\n}',
      );
      const iconBtn = css.match(/\.desktop-control-face \.spectrum-toolbar\.hosted > button\.toolbar-btn\.icon-btn \{([\s\S]*?)\n\}/);
      expect(iconBtn, 'the ⛶ geometry+reset rule exists').not.toBeNull();
      expect(iconBtn![1]).toContain('color: var(--v2-text-subdued);');
      expect(css).not.toContain('!important');
    });

    // Round-4 gap fix: 4 px is the family's key gap (the side panels'
    // control rows); the rules must outrank the skin's 3 px at (0,3,0) by
    // ONE more class, not by sheet order.
    it('the row gap is the family key gap at a specificity that beats the skin', () => {
      expect(css).toContain('.desktop-control-face .spectrum-toolbar.hosted .scope-controls-row { gap: 4px; }');
      expect(css).toContain('.desktop-control-face .spectrum-toolbar.hosted .scope-more-row { gap: 4px; }');
    });

    // Round-3 finding 1 (MUTATION KILLED: sizing the cycler 16px/13px — it
    // collapsed across both arrows and ‹ could not be clicked). The arrow
    // box/glyph sizing reaches ONLY the arrow keys; the cycler keeps
    // SpectrumToolbar's own `.step-cycler` rule (natural width).
    it('the step-arrow sizing excludes the STEP cycler', () => {
      const arrow = css.match(/\.spectrum-toolbar\.hosted \.scope-step-key:not\(\.step-cycler\) \{([\s\S]*?)\n\}/);
      expect(arrow, 'the arrow-only rule exists').not.toBeNull();
      expect(arrow![1]).toContain('width: 16px;');
      expect(arrow![1]).toContain('font-size: 13px;');
      const base = css.match(/\.spectrum-toolbar\.hosted \.scope-step-key \{([\s\S]*?)\n\}/);
      expect(base, 'the shared step-key rule exists').not.toBeNull();
      expect(base![1]).not.toContain('width:');
      expect(base![1]).not.toContain('font-size:');
    });

    // Round-4 text tokens: values the bright token, labels/arrows the
    // family idle token — mirroring ATT/AGC's dim-label/bright-value split.
    it('the measured text tokens: bright values, subdued labels and arrows', () => {
      const value = css.match(/\.spectrum-toolbar\.hosted \.scope-step-value \{([\s\S]*?)\n\}/);
      expect(value![1]).toContain('color: var(--v2-text-bright);');
      const key = css.match(/\.spectrum-toolbar\.hosted \.scope-step-key \{([\s\S]*?)\n\}/);
      expect(key![1]).toContain('color: var(--v2-text-subdued);');
      const name = css.match(/\.spectrum-toolbar\.hosted \.scope-name \{([\s\S]*?)\n\}/);
      expect(name![1]).toContain('color: var(--v2-text-subdued);');
    });

    // Round-3 finding: ⛶ and the palette select measured 28 px tall — a
    // min-height from other stylesheets was never reset. Every rule that
    // pins a height must also reset min-height.
    it('every rule that pins a row height also resets min-height', () => {
      const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)];
      const heightRules = rules.filter(([, , body]) => /height: 2\dpx/.test(body));
      expect(heightRules.length).toBeGreaterThan(0);
      for (const [selector, , body] of heightRules) {
        expect(body, `${selector.trim()} resets min-height`).toContain('min-height: 0;');
      }
    });
  });

  // PR #3598 findings 2/3 + the coordinator decision on the status text:
  // jsdom cannot compute the cascade, so pin the host rules themselves —
  // the seat hides the surface's visible readout span (compact form) and
  // keeps the status slot from shrinking.
  it('keeps the status seat compact and unshrinkable inside the row', () => {
    expect(TOOLBAR_SOURCE).toMatch(/\.scope-status-host :global\(\.scope-display-text\) \{ display: none; \}/);
    expect(TOOLBAR_SOURCE).toMatch(/\.scope-status-host :global\(\.semantic-control-panel\) \{ flex-shrink: 0; \}/);
  });

  it('mounts the compact scope status indicator inside the row, before fullscreen', () => {
    const statusProbe = createRawSnippet(() => ({ render: () => '<span data-testid="status-probe"></span>' }));
    const target = mountToolbar({ hideScopeControls: true, scopeControls: payloadProbe, scopeStatusIndicator: statusProbe });
    const seat = target.querySelector('[data-testid="toolbar-scope-status"]')!;
    expect(seat).not.toBeNull();
    expect(seat.querySelector('[data-testid="status-probe"]')).not.toBeNull();
    expect(seat.closest('.spectrum-toolbar')).not.toBeNull();
    const fullscreenBtn = target.querySelector<HTMLButtonElement>('.icon-btn')!;
    expect(fullscreenBtn.title).toBe('Expand spectrum');
    expect(fullscreenBtn.compareDocumentPosition(seat) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
  });

  it('renders no scope status seat when no snippet is provided', () => {
    const target = mountToolbar({ hideScopeControls: true, scopeControls: payloadProbe });
    expect(target.querySelector('[data-testid="toolbar-scope-status"]')).toBeNull();
  });
});

// ── MOR-5789: the corner key says what it does ─────────────────────────────
//
// The ⛶ / ✕ key never calls the browser Fullscreen API. It only flips the
// `fullscreen` flag, which SpectrumPanel turns into its `.fullscreen` class:
// that one panel grows to cover the app view inside the window, and the key
// itself stays in place to shrink it back. A tester read the old hardcoded
// "Toggle fullscreen" tooltip as the desktop shell's own "Toggle Full Screen"
// command, so the tooltip and the accessible name now follow the state and
// name the panel. Every expectation here mounts the key; the old markup with
// `title="Toggle fullscreen"` and no accessible name fails all of them.
describe('corner key name follows the panel state (MOR-5789)', () => {
  const expand = 'Expand spectrum';
  const restore = 'Restore spectrum size';

  function cornerKey(root: HTMLElement) {
    return root.querySelector<HTMLButtonElement>('.icon-btn')!;
  }

  /** Tooltip and accessible name, read the way a pointer and a screen reader do. */
  function names(key: HTMLButtonElement) {
    return { title: key.title, label: key.getAttribute('aria-label') };
  }

  it('is named for what the click does, and flips with the panel state', () => {
    const target = mountToolbar({ fullscreen: false });
    const key = cornerKey(target);
    // Docked panel: the glyph-only key carries a readable name.
    expect(names(key)).toEqual({ title: expand, label: expand });
    expect(key.textContent?.trim()).toBe('⛶');

    key.click();
    flushSync();
    expect(names(key)).toEqual({ title: restore, label: restore });
    expect(key.textContent?.trim()).toBe('✕');

    key.click();
    flushSync();
    expect(names(key)).toEqual({ title: expand, label: expand });
    expect(key.textContent?.trim()).toBe('⛶');
  });

  it('mounts an already expanded panel with the restore name', () => {
    const key = cornerKey(mountToolbar({ fullscreen: true }));
    expect(names(key)).toEqual({ title: restore, label: restore });
    expect(key.textContent?.trim()).toBe('✕');
  });

  it('reads both names from the catalog of the active locale', () => {
    const previous = getLocale();
    setLocale('ru-RU');
    try {
      const key = cornerKey(mountToolbar({ fullscreen: false }));
      expect(names(key)).toEqual({
        title: ruRU['core.spectrum.expandTitle'],
        label: ruRU['core.spectrum.expandTitle'],
      });
      expect(key.title).not.toBe(expand);
      key.click();
      flushSync();
      expect(names(key)).toEqual({
        title: ruRU['core.spectrum.restoreTitle'],
        label: ruRU['core.spectrum.restoreTitle'],
      });
      expect(key.title).not.toBe(restore);
    } finally {
      setLocale(previous);
    }
  });
});


it('keeps SPAN inert without a subscription grant', () => {
  runtimeHarness.runtime.scope.spanControl.spanHz = null;
  const target = mountToolbar();
  expect(buttons(target).find(item => item.title === 'Change the width of the displayed frequency range' && item.textContent === '▶')!.disabled).toBe(true);
  expect(target.textContent).not.toContain('±50k');
});

// ── MOR-4605: AUTO + REF on the HOSTED (desktop-v2) toolbar ────────────────

describe('hosted toolbar: AUTO REF steps the local waterfall offset (MOR-4605)', () => {
  it('enables AUTO in More, steps the semantic REF keys and never dispatches set_scope_ref', () => {
    const base = withScopeControls(topologyFixtures['1/single']);
    const onRefChange = vi.fn();
    const states: { autoFloor: boolean; autoFloorRef: number }[] = [];
    const target = document.createElement('div');
    document.body.appendChild(target);
    components.push(mount(HostedToolbarWithScopeSurface, {
      target, props: { view: base, onRefChange, onState: (state: typeof states[number]) => states.push({ ...state }) },
    }));
    flushSync();
    const last = () => states[states.length - 1]!;
    const refKey = (label: string) =>
      target.querySelector<HTMLButtonElement>(`[data-testid="scope-ref"] [aria-label="${label}"]`)!;

    // AUTO off: the semantic REF key reaches the radio callback.
    refKey('Increase scope reference').click();
    flushSync();
    expect(onRefChange).toHaveBeenCalledExactlyOnceWith(0);
    expect(last()).toEqual({ autoFloor: false, autoFloorRef: 0 });
    onRefChange.mockClear();

    target.querySelector<HTMLButtonElement>('[data-testid="scope-more"]')!.click();
    flushSync();
    const radio = target.querySelector('[data-testid="scope-more-section-radio"]')!;
    const waterfall = target.querySelector('[data-testid="scope-more-section-waterfall"]')!;
    const value = () => target.querySelector('[data-testid="scope-ref-value"]')!.textContent;
    const offsetRow = () => waterfall.querySelector('[data-testid="scope-overflow-ref"]');
    const radioRef = () => radio.querySelector('[data-testid="scope-overflow-ref"]');
    const floorKey = waterfall.querySelector<HTMLButtonElement>('[data-testid="scope-auto-floor-toggle"]')!;
    waterfall.querySelector('summary')!.click();
    expect(value()).toBe('-5');
    expect(radioRef()?.textContent).toContain('Reference level');

    floorKey.click();
    flushSync();
    expect(last().autoFloor).toBe(true);
    expect(value()).toBe('0');
    expect(radioRef()).toBeNull();
    expect(offsetRow()?.textContent).toContain('Waterfall offset');
    const rowLabel = target.querySelector('[data-testid="scope-ref"] .scope-name')!;
    expect(rowLabel.textContent?.trim()).toBe('Offset');
    expect(rowLabel.getAttribute('title')).toBe('Waterfall offset');

    refKey('Increase Waterfall offset').click();
    offsetRow()!.querySelector<HTMLButtonElement>('[aria-label="Increase Waterfall offset"]')!.click();
    flushSync();
    expect(last()).toEqual({ autoFloor: true, autoFloorRef: 10 });
    expect(value()).toBe('+10');
    expect(offsetRow()!.querySelector('output')!.textContent).toBe('+10');
    expect(onRefChange).not.toHaveBeenCalled();

    floorKey.click();
    flushSync();
    expect(value()).toBe('-5');
    expect(offsetRow()).toBeNull();
    expect(radioRef()!.querySelector('output')!.textContent).toBe('-5');
    radioRef()!.querySelector<HTMLButtonElement>('[aria-label="Increase Reference level"]')!.click();
    expect(onRefChange).toHaveBeenCalledExactlyOnceWith(0);
    expect(last()).toEqual({ autoFloor: false, autoFloorRef: 10 });
    expect(sendCommandAlarm).not.toHaveBeenCalled();
  });
});


describe('hosted scope More sections', () => {
  const storageKey = 'rigplane:panel-collapsed';

  function openMenu() {
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(HostedToolbarWithScopeSurface, {
      target,
      props: { view: withScopeControls(topologyFixtures['1/single']), onRefChange: vi.fn(), onState: vi.fn() },
    });
    components.push(component);
    flushSync();
    const clickMore = () => {
      target.querySelector<HTMLButtonElement>('[data-testid="scope-more"]')!.click();
      flushSync();
    };
    clickMore();
    const panel = target.querySelector<HTMLElement>('[data-testid="scope-more-panel"]')!;
    const sections = [...panel.querySelectorAll<HTMLDetailsElement>('details')];
    const section = (id: string) => panel.querySelector<HTMLDetailsElement>(`[data-testid="scope-more-section-${id}"]`)!;
    const toggle = (id: string) => { section(id).querySelector('summary')!.click(); flushSync(); };
    return { panel, sections, section, toggle, clickMore, target };
  }

  const ok = (body: unknown) => ({ ok: true, json: async () => body }) as Response;

  function serveBandPlan(layersResponse: Response | Promise<Response> = ok(bandPlanGoldens.layers)) {
    fetchMock.mockImplementation(async (url) => String(url).endsWith('/layers')
      ? layersResponse
      : ok(bandPlanGoldens.config.US));
  }

  it.each([
    ['en-US', ['Radio scope', 'Spectrum trace', 'Waterfall', 'Tuning', 'Band plan overlay', 'Scope data']],
    ['ru-RU', ['Скоп радио', 'Спектр', 'Водопад', 'Перестройка частоты', 'План диапазонов', 'Данные скопа']],
  ] as const)('orders and localizes all section headings in %s', (locale, headings) => {
    const previous = getLocale();
    setLocale(locale);
    try {
      const { sections } = openMenu();
      expect(sections.map((section) => section.querySelector('summary strong')!.textContent)).toEqual(headings);
      expect(sections.map((section) => section.open)).toEqual([true, false, false, false, false, false]);
      expect(localStorage.getItem(storageKey)).toBeNull();
    } finally {
      setLocale(previous);
    }
  });

  it('remembers both an opened and a closed section when More is reopened', () => {
    const menu = openMenu();
    menu.toggle('radio');
    menu.toggle('waterfall');
    expect(JSON.parse(localStorage.getItem(storageKey)!)).toEqual({
      'scope-more-radio': true, 'scope-more-waterfall': false,
    });
    menu.clickMore();
    expect(menu.target.querySelector('[data-testid="scope-more-panel"]')).toBeNull();
    menu.clickMore();
    const details = [...menu.target.querySelectorAll<HTMLDetailsElement>('details')];
    expect(details.map((section) => section.open)).toEqual([false, false, true, false, false, false]);
  });

  it('shows loading until the layer reply arrives, then empty when only EiBi is present', async () => {
    let reply!: (response: Response) => void;
    serveBandPlan(new Promise((resolve) => { reply = resolve; }));
    const menu = openMenu();
    menu.toggle('bands');
    expect(menu.section('bands').textContent).toContain('Loading band plan…');
    expect(menu.section('bands').textContent).not.toContain('No band plan loaded');
    reply(ok({ layers: bandPlanGoldens.layers.layers.filter(({ layer }) => layer === 'broadcast-eibi') }));
    await vi.waitFor(() => expect(menu.section('bands').textContent).toContain('No band plan loaded'));
    expect(menu.section('bands').textContent).not.toContain('Loading band plan…');
    expect(menu.section('bands').querySelector('[data-testid="scope-more-layers"]')).toBeNull();
  });

  it('shows a failure when the layer request fails', async () => {
    serveBandPlan({ ok: false, status: 503 } as Response);
    const menu = openMenu();
    menu.toggle('bands');
    await vi.waitFor(() => expect(menu.section('bands').textContent).toContain('Could not load the band plan'));
    expect(menu.section('bands').textContent).not.toContain('No band plan loaded');
  });

  it.each([
    ['en-US', ['US (ARRL)', 'Region 1 · Europe, Africa, Russia', 'Region 2 · The Americas', 'Region 3 · Asia-Pacific']],
    ['ru-RU', ['США (ARRL)', 'Район 1 · Европа, Африка, Россия', 'Район 2 · Северная и Южная Америка', 'Район 3 · Азия и Океания']],
    ['ja-JP', ['米国（ARRL）', '第1地域 · 欧州、アフリカ、ロシア', '第2地域 · 南北アメリカ', '第3地域 · アジア太平洋']],
  ] as const)('labels the four producer regions in %s', async (locale, labels) => {
    serveBandPlan();
    const previous = getLocale();
    setLocale(locale);
    try {
      const menu = openMenu();
      menu.toggle('bands');
      const regionLabels = () => [...menu.section('bands').querySelectorAll('.region-key')]
        .map((option) => option.textContent?.trim());
      await vi.waitFor(() => expect(regionLabels()).toEqual(labels));
    } finally {
      setLocale(previous);
    }
  });

  it('hides the flat trace keys in both placements during 3D and restores their settings', () => {
    const wasEnabled = stackedTraceStore.isStackedTraceEnabled();
    const unavailable = vi.spyOn(stackedTraceStore, 'isStackedTraceUnavailable').mockReturnValue(false);
    try {
      stackedTraceStore.setStackedTraceEnabled(false);
      const menu = openMenu();
      menu.toggle('trace');
      const trace = menu.section('trace');
      const quick = menu.target.querySelector('[data-testid="toolbar-quick-keys"]')!;
      const quickKey = (label: string) => [...quick.querySelectorAll('button')]
        .find((key) => key.textContent?.trim() === label);
      const traceKey = (label: string) => trace.querySelector<HTMLButtonElement>(`[aria-label="${label}"]`);
      const stacked = trace.querySelector<HTMLButtonElement>('[data-testid="scope-3d-toggle"]')!;
      quickKey('AVG')!.click();
      flushSync();
      expect(traceKey('Average')!.getAttribute('aria-pressed')).toBe('false');
      expect(traceKey('Peak hold')!.getAttribute('aria-pressed')).toBe('true');

      stacked.click();
      flushSync();
      expect(stacked.getAttribute('aria-pressed')).toBe('true');
      expect(quickKey('AVG')).toBeUndefined();
      expect(quickKey('PEAK')).toBeUndefined();
      expect(traceKey('Average')).toBeNull();
      expect(traceKey('Peak hold')).toBeNull();

      stacked.click();
      flushSync();
      expect(stacked.getAttribute('aria-pressed')).toBe('false');
      expect(quickKey('AVG')!.getAttribute('aria-pressed')).toBe('false');
      expect(quickKey('PEAK')!.getAttribute('aria-pressed')).toBe('true');
      expect(traceKey('Average')!.getAttribute('aria-pressed')).toBe('false');
      expect(traceKey('Peak hold')!.getAttribute('aria-pressed')).toBe('true');
    } finally {
      stackedTraceStore.setStackedTraceEnabled(wasEnabled);
      unavailable.mockRestore();
    }
  });

  it('keeps 3D disabled with a visible WebGL2 reason', () => {
    const unavailable = vi.spyOn(stackedTraceStore, 'isStackedTraceUnavailable').mockReturnValue(true);
    try {
      const menu = openMenu();
      menu.toggle('trace');
      const section = menu.section('trace');
      const key = section.querySelector<HTMLButtonElement>('[data-testid="scope-3d-toggle"]')!;
      expect(key.disabled).toBe(true);
      expect(section.textContent).toContain('3D view is not available: this browser provides no WebGL2');
    } finally {
      unavailable.mockRestore();
    }
  });

  it('renders labels and hints for choices, toggles, steppers, layers and actions', async () => {
    serveBandPlan();
    const menu = openMenu();
    await vi.waitFor(() => expect(menu.panel.querySelector('[data-testid="scope-more-layers"]')).not.toBeNull());
    for (const [id, label, hint] of [
      ['radio', 'Sweep mode', 'Around the VFO, or between fixed edges'],
      ['trace', 'Average', 'Smooths the trace over time'],
      ['waterfall', 'Brightness', 'Shifts the whole waterfall lighter or darker'],
      ['waterfall', 'Colours', 'Choose the waterfall palette'],
      ['tuning', 'Tuning step', 'Frequency change per click or key'],
      ['bands', 'Show', 'Tap to show or hide a layer'],
      ['bands', 'Shortwave broadcast schedule', 'Opens the EiBi station browser'],
      ['data', 'Live scope data', 'Switch off to stop the data stream and save bandwidth'],
    ]) {
      const copy = [...menu.section(id).querySelectorAll('.more-copy')].find((node) => node.querySelector('strong')?.textContent === label);
      expect(copy?.querySelector('small')?.textContent, label).toBe(hint);
    }
    const waterfall = menu.section('waterfall');
    expect(waterfall.querySelector('[data-testid="scope-auto-floor-toggle"]')?.getAttribute('title'))
      .toBe('Follows the noise level so noise stays dark');
    expect(waterfall.textContent).toContain('Follows the noise level so noise stays dark');
    expect(waterfall.querySelector('select')?.title).toBe('Choose the waterfall palette');
    expect(menu.section('radio').querySelector('[data-testid="scope-mode-0"]')?.getAttribute('title'))
      .toBe('Around the VFO, or between fixed edges');
    expect(menu.section('bands').textContent).toContain('Amateur segments');
    expect(menu.section('waterfall').querySelector('option[value="grayscale"]')?.textContent).toBe('Grey');
  });

  it('renders menu copy, options, and accessible labels through the pseudo-locale', async () => {
    serveBandPlan();
    const previous = getLocale();
    setLocale('qps-ploc');
    try {
      const menu = openMenu();
      await vi.waitFor(() => expect(menu.panel.querySelector('[data-testid="scope-more-layers"]')).not.toBeNull());
      for (const id of ['trace', 'waterfall', 'tuning', 'bands', 'data']) menu.toggle(id);
      const walker = document.createTreeWalker(menu.panel, NodeFilter.SHOW_TEXT);
      const strings: string[] = [];
      while (walker.nextNode()) {
        const value = walker.currentNode.textContent?.trim();
        if (value) strings.push(value);
      }
      for (const node of [menu.panel, ...menu.panel.querySelectorAll('[aria-label], [title]')]) {
        for (const attr of ['aria-label', 'title']) {
          const value = node.getAttribute(attr);
          if (value) strings.push(value);
        }
      }
      expect(strings.length).toBeGreaterThan(50);
      for (const value of strings) expect(value).toMatch(/^⟦.*⟧$/u);
    } finally {
      setLocale(previous);
    }
  });
});

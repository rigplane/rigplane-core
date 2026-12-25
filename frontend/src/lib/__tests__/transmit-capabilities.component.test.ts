import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { flushSync, mount, tick, unmount } from 'svelte';
import { TRANSMIT_CAPABILITIES, NEVER_GUARDED, CAPABILITY_ATTRIBUTE } from '../transmit-capabilities';
import { setLocale, t } from '../i18n';
import { fixtureById } from '../../../fixtures/catalog';
import { harness, IDLE_TX } from '../../../fixtures/harness-state';
import { setCapabilities, clearCapabilities } from '../stores/capabilities.svelte';
import { setRadioState, resetRadioState } from '../stores/radio.svelte';
import { setRadioPowerOn } from '../stores/connection.svelte';
import { getLayout, registerLayout, type LayoutManifest } from '../../presentation/layouts/contract';
import { desktopV2Layout } from '../../presentation/layouts/declarations';
import { readWorkspace } from '../../presentation/workspace/contract';
import { resolveSurfacePlan, SURFACE_PLAN_CONTEXT_KEY } from '../../presentation/workspace/resolution';
import { loadSkin, resolveSkinId, type SkinId } from '../../skins/registry';
import { getAvailableThemes, setTheme } from '../../components-v2/theme/theme-switcher';
import { applyDesignLanguage, DESIGN_LANGUAGES } from '../../../fixtures/languages';
import HostedRadioLayoutFixture from '../../components-v2/layout/__tests__/fixtures/HostedRadioLayoutFixture.svelte';
import TxAuxScalarHostFixture from '../../semantic/__tests__/fixtures/TxAuxScalarHostFixture.svelte';
import RitXitScanInstrumentHostFixture from '../../semantic/__tests__/fixtures/RitXitScanInstrumentHostFixture.svelte';
import FiniteControlRendererFixture from '../../primitives/control-instruments/__tests__/support/FiniteControlRendererFixture.svelte';
import { createFiniteRendererContext, type FiniteControlAppearance } from '../../primitives/control-instruments/control-instrument-renderer.svelte';
import { topologyFixtures, withTxAux, withRitXit, withCwKeyer, withAntenna } from '../../semantic/fixtures/topologies';
import RxTxSurface from '../../semantic/RxTxSurface.svelte';
import CwKeyerInstrumentHostFixture from '../../semantic/__tests__/fixtures/CwKeyerInstrumentHostFixture.svelte';
import AntennaInstrumentHostFixture from '../../semantic/__tests__/fixtures/AntennaInstrumentHostFixture.svelte';
import RepeaterSurface from '../../semantic/RepeaterSurface.svelte';
import ManagedTotControl from '../../components-v2/controls/ManagedTotControl.svelte';
import TxMicProcessingControl from '../../components-v2/controls/TxMicProcessingControl.svelte';
import TxInputDeviceControl from '../../components-v2/controls/TxInputDeviceControl.svelte';
import PttFab from '../../components-v2/controls/PttFab.svelte';
import TxPanel from '../../components-v2/panels/TxPanel.svelte';
import RitXitPanel from '../../components-v2/panels/RitXitPanel.svelte';
import VoxPanel from '../../components-v2/panels/VoxPanel.svelte';
import type { RepeaterReceiverViewModel, TxAuxField } from '../../semantic/radio-view-model';
import * as componentKitActivation from '../../component-kits/activation';

vi.mock('../runtime', async () => {
  const fixture = await import('../../../fixtures/stubs/runtime');
  const { runtime } = await import('../runtime/frontend-runtime');
  return {
    ...fixture,
    runtime,
  };
});
vi.mock('../runtime/frontend-runtime', async () => {
  const fixture = await import('../../../fixtures/stubs/runtime');
  return {
    runtime: {
      ...fixture.runtime,
      get state() { return harness.state; },
      get caps() { return harness.caps; },
      pttStyle: 'latch',
      // StatusBar arms an 800 ms identify timer; the long locale matrix outlives it.
      system: { identifyFrequency: async () => null },
      onTxAudioDied: () => () => {},
      acquireHardwareScope: () => ({}),
      releaseHardwareScope: () => {},
    },
  };
});
vi.mock('../runtime/tx-controller/managed-app-host', async () =>
  import('../../../fixtures/stubs/app-host'));
vi.mock('../runtime/adapters/mod-input-tx-guard.svelte', async () =>
  import('../../../fixtures/stubs/mod-input-tx-guard'));
vi.mock('../runtime/adapters/panel-adapters', async (importOriginal) => ({
  ...await importOriginal<typeof import('../runtime/adapters/panel-adapters')>(),
  ...await import('../../../fixtures/stubs/panel-adapters'),
}));
vi.mock('../../components/spectrum/SpectrumPanel.svelte', async () =>
  import('../../components-v2/layout/__tests__/SpectrumPanelStub.svelte'));
vi.mock('../local-extensions/LocalExtensionsHost.svelte', async () =>
  import('../../components-v2/layout/__tests__/SpectrumPanelStub.svelte'));

const markerSelector = `[${CAPABILITY_ATTRIBUTE}]`;
const LOCALE_MATRIX_TIMEOUT_MS = 30_000;
const desktopControlsCss = readFileSync(
  resolve(dirname(fileURLToPath(import.meta.url)), '../../skins/desktop-v2/semantic-controls.css'), 'utf8',
);

// Keep this total over the registry's type, including QA layouts and mobile.
const layouts = {
  'desktop-v2': 'latch', 'sdr-test': 'latch', 'lcd-cockpit': 'latch', 'lcd-scope': 'latch',
  'peer-split': null, 'unified-instrument': null, 'panadapter-first': null,
  'dual-receiver-cockpit': 'latch', 'flagship-probe': 'latch', 'dual-sdr-face': null,
  mobile: 'hold',
} satisfies Record<SkinId, 'latch' | 'hold' | null>;

const seen = new Set<string>();
const idleTx = { phase: 'idle', intent: null, radioTx: 'off', txRisk: 'none', fault: null } as const;
const finiteAppearance = {
  action: FiniteControlRendererFixture as FiniteControlAppearance['action'],
  toggle: FiniteControlRendererFixture as FiniteControlAppearance['toggle'],
  choice: FiniteControlRendererFixture as FiniteControlAppearance['choice'],
} satisfies FiniteControlAppearance;
const originalViewport = { width: window.innerWidth, height: window.innerHeight };
let component: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;
let layoutMounts = 0;

beforeEach(() => {
  layoutMounts = 0;
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 204 })));
  const fixture = fixtureById('topology-2-main-sub')!;
  const state = fixture.state()!;
  const readings = {
    powerLevel: 0.5, tunerStatus: 0, voxOn: false, compressorOn: false, monitorOn: false,
    micGain: 128, driveGain: 128, compressorLevel: 64, monitorGain: 64,
    ritOn: true, ritTx: false, ritFreq: 125,
  };
  harness.state = {
    ...state, ...readings,
    fieldStatus: {
      ...state.fieldStatus,
      ...Object.fromEntries(Object.keys(readings).map((field) => [field, {
        ...state.fieldStatus!.split, storePath: field,
      }])),
    },
  };
  const caps = fixture.caps()!;
  harness.caps = { ...caps, capabilities: [...caps.capabilities, 'vfo_swap', 'vfo_equalize'] };
  harness.tx = { ...IDLE_TX };
  harness.calls = [];
  setCapabilities(harness.caps!);
  if (harness.state) setRadioState(harness.state);
  setRadioPowerOn(true);
  Object.defineProperty(window, 'innerWidth', { value: 390, configurable: true, writable: true });
  Object.defineProperty(window, 'innerHeight', { value: 844, configurable: true, writable: true });
  target = document.createElement('div');
  document.body.append(target);
});

afterEach(async () => {
  if (component) await unmount(component);
  component = undefined;
  target.remove();
  resetRadioState(); clearCapabilities(); setRadioPowerOn(null);
  setLocale('en-US');
  setTheme('default');
  window.innerWidth = originalViewport.width;
  window.innerHeight = originalViewport.height;
  delete document.documentElement.dataset.designLanguage;
  delete document.documentElement.dataset.languageMode;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function render(skin: SkinId) {
  layoutMounts++;
  const manifest = getLayout(skin);
  const plan = manifest && resolveSurfacePlan(manifest, readWorkspace({ version: 1 }).workspace);
  const context = plan ? new Map([[SURFACE_PLAN_CONTEXT_KEY, () => plan]]) : new Map();
  if (skin === 'desktop-v2' || skin === 'sdr-test') {
    component = mount(HostedRadioLayoutFixture, { target, context, props: { skinId: skin } });
  } else {
    const Skin = await loadSkin(skin);
    component = mount(Skin, { target, context });
  }
  flushSync();
}

function assertCapability(control: Element | null, capability: { readonly id: string }) {
  expect(control, `harness case for ${capability.id}`).not.toBeNull();
  expect(control!.closest(markerSelector)?.getAttribute(CAPABILITY_ATTRIBUTE)).toBe(capability.id);
  seen.add(capability.id);
}

/**
 * MOR-5701: the TX input device picker renders only where the browser offers
 * a device list (jsdom has none). Returns the undo.
 */
function offerInputDevices(): () => void {
  const device = (kind: string, deviceId: string, label: string) =>
    ({ kind, deviceId, label, groupId: 'g1', toJSON: () => ({}) }) as MediaDeviceInfo;
  Object.defineProperty(navigator, 'mediaDevices', {
    value: {
      enumerateDevices: async () => [device('audioinput', 'laptop', 'Laptop Microphone')],
      addEventListener() {},
      removeEventListener() {},
    },
    configurable: true,
  });
  return () => { delete (navigator as { mediaDevices?: unknown }).mediaDevices; };
}

function assertIdentifiers() {
  const allowed = Object.values(TRANSMIT_CAPABILITIES).map(({ id }) => id);
  for (const control of target.querySelectorAll(markerSelector)) {
    const id = control.getAttribute(CAPABILITY_ATTRIBUTE)!;
    expect(allowed).toContain(id);
  }
  const unkeys = target.querySelectorAll('.rx-tx-unkey, .m-ls-unkey, .ptt-fab-latched, .ptt-latched');
  for (const unkey of unkeys) {
    expect(unkey.closest(markerSelector), NEVER_GUARDED.unkey.reason).toBeNull();
    expect(unkey.hasAttribute('data-rp-unkey'), 'a release control is marked (MOR-6412)').toBe(true);
  }
  expect(target.querySelector(markerSelector)).not.toBeNull();
}

function assertLayoutIdentifiers(skin: SkinId) {
  if (skin === 'dual-sdr-face') {
    // This self-contained face supplies readonlyDisplay, with no TX callbacks.
    expect(target.querySelector('[data-testid="dual-sdr-face"]')).not.toBeNull();
    expect(target.querySelector(markerSelector)).toBeNull();
    const txPlaceholders = target.querySelectorAll<HTMLButtonElement>('[data-control="vox"], [data-control="comp"]');
    expect(txPlaceholders).toHaveLength(2);
    for (const placeholder of txPlaceholders) expect(placeholder.disabled).toBe(true);
    return;
  }
  assertIdentifiers();
  // Select operations by their independent DOM identities, so removing their
  // capability attribute cannot remove them from the assertions.
  const operations = [
    ['[data-vfo-split]', TRANSMIT_CAPABILITIES.split],
    ['[data-vfo-swap], [data-vfo-equalize]', TRANSMIT_CAPABILITIES.vfoTransfer],
    ['[data-testid="tx-aux-rfPower"]', TRANSMIT_CAPABILITIES.rfPower],
    ['[data-testid="tx-aux-atu"]', TRANSMIT_CAPABILITIES.atu],
    ['[data-testid="tx-aux-atu-tune"]', TRANSMIT_CAPABILITIES.tune],
    ['[data-testid="tx-aux-vox"]', TRANSMIT_CAPABILITIES.vox],
    ['[data-testid="tx-aux-compressor"], [data-testid="tx-aux-monitor"]', TRANSMIT_CAPABILITIES.txSettings],
    ['[data-testid="cw-keyer-keyerSpeed"], [data-testid="cw-keyer-reverse-paddle"]', TRANSMIT_CAPABILITIES.txSettings],
    ['[data-testid="cw-keyer-break-in"] button, [data-testid="cw-keyer-breakInDelay"]', TRANSMIT_CAPABILITIES.cwBreakIn],
    ['[data-testid="ritxit-rit-toggle"], [data-testid="ritxit-xit-toggle"], [data-testid="ritxit-clear"], [data-testid="ritxit-offset"]', TRANSMIT_CAPABILITIES.ritXit],
    ['[data-testid="mod-input-select"], [data-testid="rx-audio-mod-select"], [data-testid="rx-audio-mod-set-lan"]', TRANSMIT_CAPABILITIES.txSettings],
    ['.repeater-surface button, .repeater-surface input, .repeater-surface select', TRANSMIT_CAPABILITIES.repeater],
    ['[data-testid="filter-data-mode"] button, [data-testid="standard-data-mode"] button', TRANSMIT_CAPABILITIES.txSettings],
  ] as const;
  for (const [selector, capability] of operations) {
    for (const control of target.querySelectorAll(selector)) assertCapability(control, capability);
  }
  for (const field of ['micGain', 'driveGain', 'voxGain', 'antiVoxGain', 'voxDelay', 'compressorLevel', 'monitorLevel']) {
    for (const control of target.querySelectorAll(`[data-testid="tx-aux-${field}"]`)) {
      assertCapability(control, TRANSMIT_CAPABILITIES.txSettings);
    }
  }
  const keyMode = layouts[skin];
  if (keyMode === null) {
    expect(target.querySelector('.peer-split-glass')).not.toBeNull();
    expect(target.querySelector('.rx-tx-key, .ptt-fab')).toBeNull();
  } else {
    assertCapability(target.querySelector(keyMode === 'hold' ? '.ptt-fab' : '.rx-tx-key'),
      keyMode === 'hold' ? TRANSMIT_CAPABILITIES.txHold : TRANSMIT_CAPABILITIES.txKey);
  }
}

describe('transmit capability DOM contract (MOR-4837)', () => {
  it.each(['auto', 'standard'] as const)('renders the %s layout preference', async (layoutPreference) => {
    const skin = resolveSkinId({ capabilities: harness.caps, layoutPreference, isMobile: false, hasAnyScope: true });
    await render(skin);
    assertLayoutIdentifiers(skin);
  });
  it.each(Object.keys(layouts) as SkinId[])('%s uses registered IDs in fresh locale renders', async (skin) => {
    setLocale('en-US');
    await render(skin);
    assertLayoutIdentifiers(skin);
    const identifiers = () => Array.from(target.querySelectorAll(markerSelector),
      (element) => element.getAttribute(CAPABILITY_ATTRIBUTE)).sort();
    const english = identifiers();
    for (const locale of ['en-US', 'ru-RU', 'ja-JP'] as const) {
      if (locale !== 'en-US') {
        await unmount(component!);
        component = undefined;
        setLocale(locale);
        await render(skin);
      }
      expect(identifiers(), `${skin}/${locale}/fresh`).toEqual(english);
      for (const theme of getAvailableThemes()) {
        setTheme(theme.id);
        flushSync();
        assertLayoutIdentifiers(skin);
        expect(identifiers(), `${skin}/${theme.id}/${locale}`).toEqual(english);
      }
      for (const language of DESIGN_LANGUAGES) {
        await applyDesignLanguage(new URLSearchParams({ language }));
        flushSync();
        assertLayoutIdentifiers(skin);
        expect(identifiers(), `${skin}/${language}/${locale}`).toEqual(english);
      }
    }
    expect(layoutMounts).toBe(3);
  }, LOCALE_MATRIX_TIMEOUT_MS);
});

describe('operation variants and composite renderers', () => {
  it('marks the semantic RF-power control in the Standard settings editor', async () => {
    await render('desktop-v2');
    const opener = target.querySelector<HTMLButtonElement>('.standard-tx-disclosure[aria-label="RF POWER settings"]');
    expect(opener).not.toBeNull();
    opener!.click();
    flushSync();
    assertCapability(target.querySelector('[data-testid="tx-aux-rfPower"] [role="slider"]'),
      TRANSMIT_CAPABILITIES.rfPower);
    assertLayoutIdentifiers('desktop-v2');
  });
  it.each([false, true])('only marks phone setup power-on (radio on=%s)', async (on) => {
    setRadioPowerOn(on);
    await render('mobile');
    target.querySelector<HTMLButtonElement>('.m-settings-btn')!.click();
    flushSync();
    expect(target.querySelector('.m-radio-power')?.getAttribute(CAPABILITY_ATTRIBUTE))
      .toBe(on ? null : TRANSMIT_CAPABILITIES.powerOn.id);
    if (!on) assertCapability(target.querySelector('.m-radio-power'), TRANSMIT_CAPABILITIES.powerOn);
    assertIdentifiers();
  });
  it.each(['essentials', 'rit', 'tx'])('marks controls in the phone %s tab and its RF-power sheet', async (tab) => {
    await render('mobile');
    const chip = target.querySelector<HTMLButtonElement>(`[aria-controls="m-chip-panel-${tab}"]`);
    expect(chip).not.toBeNull();
    chip!.click();
    flushSync();
    assertIdentifiers();
    if (tab === 'tx') {
      const power = target.querySelector<HTMLButtonElement>('.m-tx-info')!;
      expect(power).not.toBeNull();
      expect(power.disabled).toBe(false);
      expect(power.closest(markerSelector), 'opening the RF-power editor is not a TX operation').toBeNull();
      power.click();
      flushSync();
      const slider = target.querySelector('[role="slider"]');
      expect(slider).not.toBeNull();
      expect(slider!.closest(markerSelector)?.getAttribute(CAPABILITY_ATTRIBUTE))
        .toBe(TRANSMIT_CAPABILITIES.rfPower.id);
    }
  });
  it('marks the legacy TX panel controls and its open settings', () => {
    component = mount(TxPanel, { target });
    flushSync();
    const buttons = Array.from(target.querySelectorAll<HTMLButtonElement>('.tx-button-grid > button'));
    expect(buttons).toHaveLength(6);
    const expected = [
      TRANSMIT_CAPABILITIES.atu, TRANSMIT_CAPABILITIES.tune, TRANSMIT_CAPABILITIES.vox,
      TRANSMIT_CAPABILITIES.txSettings, TRANSMIT_CAPABILITIES.txSettings,
    ];
    for (const [index, capability] of expected.entries()) {
      assertCapability(buttons[index], capability);
    }
    buttons.at(-1)!.click();
    flushSync();
    expect(target.querySelector('.tx-modal')).not.toBeNull();
    const slots = target.querySelectorAll('.tx-level-slot');
    expect(slots.length).toBeGreaterThan(0);
    for (const [index, slot] of Array.from(slots).entries()) {
      const capability = index === 0 ? TRANSMIT_CAPABILITIES.rfPower : TRANSMIT_CAPABILITIES.txSettings;
      assertCapability(slot, capability);
    }
    assertIdentifiers();
  });

  it('keeps the legacy TX panel lock-release action unmarked', () => {
    harness.tx = { ...IDLE_TX, phase: 'active', intent: 'latched', radioTx: 'on', txRisk: 'confirmed-on' };
    component = mount(TxPanel, { target });
    flushSync();
    const release = target.querySelector('.ptt-button.ptt-latched');
    expect(release).not.toBeNull();
    expect(release!.closest(markerSelector), NEVER_GUARDED.unkey.reason).toBeNull();
    assertIdentifiers();
  });

  it('marks every legacy RIT/XIT control', () => {
    component = mount(RitXitPanel, { target });
    flushSync();
    const controls = target.querySelectorAll('button, [role="slider"]');
    expect(controls.length).toBeGreaterThan(0);
    for (const control of controls) {
      assertCapability(control, TRANSMIT_CAPABILITIES.ritXit);
    }
    assertIdentifiers();
  });

  it('marks VOX enablement and its gain/delay controls', () => {
    component = mount(VoxPanel, { target, props: {
      voxOn: true, voxGain: 50, antiVoxGain: 20, voxDelay: 5,
      onVoxToggle() {}, onVoxGainChange() {}, onAntiVoxGainChange() {}, onVoxDelayChange() {},
    } });
    flushSync();
    expect(target.querySelector('button')?.getAttribute(CAPABILITY_ATTRIBUTE)).toBe(TRANSMIT_CAPABILITIES.vox.id);
    const settings = target.querySelectorAll('[role="slider"]');
    expect(settings.length).toBeGreaterThan(0);
    for (const control of settings) {
      expect(control.closest(markerSelector)?.getAttribute(CAPABILITY_ATTRIBUTE))
        .toBe(TRANSMIT_CAPABILITIES.txSettings.id);
    }
    assertIdentifiers();
  });
  it.each([false, true])('keys explicitly and keeps Unkey unmarked (momentary=%s)', (momentary) => {
    const unkey = vi.fn();
    component = mount(RxTxSurface, { target, props: {
      view: topologyFixtures['1/single'], tx: idleTx, momentary,
      onRequestKey: vi.fn(), onRequestUnkey: unkey,
    } });
    flushSync();
    assertIdentifiers();
    assertCapability(target.querySelector('.rx-tx-key'), momentary ? TRANSMIT_CAPABILITIES.txHold : TRANSMIT_CAPABILITIES.txKey);
    const release = target.querySelector<HTMLButtonElement>('.rx-tx-unkey')!;
    expect(release).not.toBeNull();
    expect(release.disabled).toBe(false);
    release.click();
    expect(unkey).toHaveBeenCalledOnce();
  });

  it.each([false, true])('marks native and custom TX auxiliary renderers (custom=%s)', (custom) => {
    component = mount(TxAuxScalarHostFixture, { target, props: {
      view: withTxAux(topologyFixtures['1/single']), tx: idleTx, presentation: 'grouped',
      ...(custom ? { finiteAppearance, rendererContext: createFiniteRendererContext() } : {}),
    } });
    flushSync();
    assertIdentifiers();
    for (const field of ['rfPower', 'micGain', 'driveGain', 'voxGain', 'antiVoxGain', 'voxDelay', 'compressorLevel', 'monitorLevel']) {
      const control = target.querySelector(`[data-testid="tx-aux-${field}"] [role="slider"]`);
      assertCapability(control, field === 'rfPower' ? TRANSMIT_CAPABILITIES.rfPower : TRANSMIT_CAPABILITIES.txSettings);
    }
    const expected = [
      ['ATU', 'atu', TRANSMIT_CAPABILITIES.atu],
      ['VOX', 'vox', TRANSMIT_CAPABILITIES.vox],
      ['COMP', 'compressor', TRANSMIT_CAPABILITIES.txSettings],
      ['MON', 'monitor', TRANSMIT_CAPABILITIES.txSettings],
      ['TUNE', 'atu-tune', TRANSMIT_CAPABILITIES.tune],
    ] as const;
    for (const [label, field, capability] of expected) {
      const testId = custom ? `external-${label}` : `tx-aux-${field}`;
      const control = target.querySelector(`[data-testid="${testId}"]`);
      assertCapability(control, capability);
    }
  });

  it.each([false, true])('marks RIT/XIT, offset and clear with either renderer (custom=%s)', (custom) => {
    component = mount(RitXitScanInstrumentHostFixture, { target, props: {
      view: withRitXit(topologyFixtures['1/single']),
      ...(custom ? { finiteAppearance, rendererContext: createFiniteRendererContext() } : {}),
    } });
    flushSync();
    assertIdentifiers();
    if (custom) for (const label of ['RIT', 'XIT', 'CLEAR']) {
      const control = target.querySelector(`[data-testid="external-${label}"]`);
      expect(control).not.toBeNull();
      expect(control!.closest(markerSelector)?.getAttribute(CAPABILITY_ATTRIBUTE))
        .toBe(TRANSMIT_CAPABILITIES.ritXit.id);
    }
  });

  it('marks CW break-in and delay but leaves RX AUTO TUNE unmarked', () => {
    component = mount(CwKeyerInstrumentHostFixture, { target, props: {
      view: withCwKeyer(topologyFixtures['1/single']), autoTuneAvailable: true,
      breakInChoices: [{ value: 0, label: 'OFF' }, { value: 1, label: 'SEMI' }, { value: 2, label: 'FULL' }],
    } });
    flushSync();
    assertIdentifiers();
    assertCapability(target.querySelector('[data-testid="cw-keyer-break-in"] button'), TRANSMIT_CAPABILITIES.cwBreakIn);
    const correction = target.querySelector('[data-testid="cw-keyer-auto-tune"]');
    expect(correction).not.toBeNull();
    expect(correction!.closest(markerSelector), NEVER_GUARDED.cwAutoTune.reason).toBeNull();
    expect(target.querySelector('[data-testid="cw-keyer-break-in"] button')).not.toBeNull();
  });

  it('marks repeater tone, shift and offset controls', () => {
    const known = <T,>(value: T): TxAuxField<T> => ({
      reading: { status: 'known', value }, availability: { structural: true, operational: true },
    });
    const receiver: RepeaterReceiverViewModel = {
      inRepeaterBand: known(true), toneMode: known('tone'), toneFreq: known(885),
      shift: known('plus'), offsetHz: known(600000),
    };
    component = mount(RepeaterSurface, { target, props: { view: {
      ...topologyFixtures['1/single'], repeater: {
        main: receiver, sub: { ...receiver, inRepeaterBand: known(false) },
        shiftChoices: ['simplex', 'plus', 'minus'],
      },
    } } });
    flushSync();
    assertIdentifiers();
    assertCapability(target.querySelector('.repeater-surface button'), TRANSMIT_CAPABILITIES.repeater);
  });

  it('portrait FAB shows TX only on the readback claim', async () => {
    const hold = { attach: () => ({ update() {}, destroy() {} }), abort() {}, destroy() {} };
    // All claim values, momentary (held) and latched: TX / TX LOCK only
    // once the readback says on; unconfirmed keeps its mark; every other
    // claim reads as waiting, never as transmitting (MOR-5433 round 3).
    const cases = [
      { mode: 'held', claim: 'on-air', label: 'TX' },
      { mode: 'held', claim: 'unconfirmed', label: 'TX…' },
      { mode: 'held', claim: 'keying', label: 'PTT' },
      { mode: 'held', claim: 'owed', label: 'PTT' },
      { mode: 'held', claim: 'none', label: 'PTT' },
      { mode: 'latched', claim: 'on-air', label: 'TX LOCK' },
      { mode: 'latched', claim: 'unconfirmed', label: 'TX… LOCK' },
      { mode: 'latched', claim: 'keying', label: 'KEYING…' },
      { mode: 'latched', claim: 'owed', label: 'KEYING…' },
      { mode: 'latched', claim: 'none', label: 'KEYING…' },
    ] as const;
    for (const { mode, claim, label } of cases) {
      component = mount(PttFab, { target, props: { mode, claim, hold } });
      flushSync();
      const text = target.querySelector('button')!.textContent!.trim();
      expect(text, `${mode}/${claim}`).toBe(label);
      if (claim !== 'on-air') expect(text, `${mode}/${claim}`).not.toBe(mode === 'latched' ? 'TX LOCK' : 'TX');
      await unmount(component);
    }
  });

  it('keeps the phone TX-lock release unmarked', () => {
    const hold = { attach: () => ({ update() {}, destroy() {} }), abort() {}, destroy() {} };
    component = mount(PttFab, { target, props: { mode: 'latched', hold } });
    flushSync();
    const release = target.querySelector('button')!;
    expect(release.closest(markerSelector), NEVER_GUARDED.unkey.reason).toBeNull();
    expect(release.hasAttribute('data-rp-unkey')).toBe(true);
  });

  it.each([
    ['ptt-strip-unkey', { releaseRequired: true }],
    ['ptt-fab-unkey', { releaseRequired: true, radioTx: 'on' }],
  ] as const)('marks the portrait release %s (MOR-6412)', async (testId, owed) => {
    harness.tx = { ...IDLE_TX, ...owed };
    await render('mobile');
    expect(target.querySelector(`[data-testid="${testId}"]`)!.hasAttribute('data-rp-unkey')).toBe(true);
  });

  it('also marks the phone landscape PTT', async () => {
    window.innerWidth = 844; window.innerHeight = 390;
    await render('mobile');
    assertIdentifiers();
    expect(target.querySelector('.m-ls-ptt')).not.toBeNull();
  });
});


describe('timeout, microphone path and emergency power-off', () => {
  it('marks the timeout Save operation at its shared definition', () => {
    component = mount(ManagedTotControl, { target });
    flushSync();
    assertCapability(target.querySelector('[data-testid="managed-tot-save"]'), TRANSMIT_CAPABILITIES.txTimeoutSave);
    assertIdentifiers();
  });

  it('marks both microphone-path choices at their shared definition', () => {
    component = mount(TxMicProcessingControl, { target });
    flushSync();
    const choices = target.querySelectorAll('input[type="radio"]');
    expect(choices).toHaveLength(2);
    for (const choice of choices) {
      assertCapability(choice, TRANSMIT_CAPABILITIES.txMicPath);
    }
    assertIdentifiers();
  });

  it.each(['desktop', 'phone'] as const)('marks the microphone path in its %s host', async (host) => {
    await render(host === 'phone' ? 'mobile' : 'desktop-v2');
    if (host === 'phone') {
      target.querySelector<HTMLButtonElement>('[aria-controls="m-chip-panel-tx"]')!.click();
      flushSync();
      target.querySelector<HTMLButtonElement>('.m-tx-settings-btn')!.click();
    } else {
      target.querySelector<HTMLButtonElement>('.settings-btn')!.click();
    }
    flushSync();
    const choices = target.querySelectorAll('[data-testid="tx-mic-processing"] input');
    expect(choices).toHaveLength(2);
    for (const choice of choices) assertCapability(choice, TRANSMIT_CAPABILITIES.txMicPath);
  });

  // MOR-5701: the TX input device picker is the same operation ("which
  // microphone the next capture opens"). MOR-5791: a bare TxPanel hosts
  // neither anymore — the desktop Settings transmit section and the phone TX
  // sheet each host the one copy.
  it('marks the TX input device picker at the shared definition', () => {
    const undo = offerInputDevices();
    try {
      component = mount(TxInputDeviceControl, { target });
      flushSync();
      assertCapability(
        target.querySelector('[data-testid="tx-input-device-select"]'), TRANSMIT_CAPABILITIES.txMicPath,
      );
      assertIdentifiers();
    } finally {
      undo();
    }
  });

  it.each(['desktop', 'phone'] as const)('hosts the TX input device picker in its %s host', async (host) => {
    const undo = offerInputDevices();
    try {
      await render(host === 'phone' ? 'mobile' : 'desktop-v2');
      if (host === 'phone') {
        target.querySelector<HTMLButtonElement>('[aria-controls="m-chip-panel-tx"]')!.click();
        flushSync();
        target.querySelector<HTMLButtonElement>('.m-tx-settings-btn')!.click();
      } else {
        target.querySelector<HTMLButtonElement>('.settings-btn')!.click();
      }
      flushSync();
      assertCapability(
        target.querySelector('[data-testid="tx-input-device-select"]'), TRANSMIT_CAPABILITIES.txMicPath,
      );
      // Right after the processing switch, never somewhere else in the section.
      const processing = target.querySelector('[data-testid="tx-mic-processing"]')!;
      expect(processing.nextElementSibling?.querySelector('[data-testid="tx-input-device-select"]')).not.toBeNull();
    } finally {
      undo();
    }
  });

  it('opens a TX LEVELS dialog with localized chrome and no microphone controls when unhosted', () => {
    component = mount(TxPanel, { target });
    flushSync();
    const trigger = target.querySelector<HTMLButtonElement>('.tx-button-grid > button:last-child')!;
    expect(trigger.textContent).toContain(t('core.settings.txLevels.trigger'));
    trigger.click();
    flushSync();
    const dialog = target.querySelector('.tx-modal')!;
    expect(dialog.getAttribute('aria-label')).toBe(t('core.settings.txLevels.dialogLabel'));
    expect(dialog.querySelector('.modal-title')?.textContent).toBe(t('core.settings.txLevels.title'));
    expect(dialog.querySelector('.modal-close')?.getAttribute('aria-label')).toBe(t('common.action.close'));
    expect(target.querySelector('.modal-backdrop')?.getAttribute('aria-label'))
      .toBe(t('core.settings.txLevels.close'));
    expect(dialog.querySelectorAll('[data-testid="tx-mic-processing"], [data-testid="tx-input-device"]'))
      .toHaveLength(0);
    // No layout provides the transmit section here, so no link either.
    expect(dialog.querySelector('a.tx-audio-settings-link')).toBeNull();
  });

  it('shows a localized reason for a level the radio has not reported', () => {
    harness.state = { ...harness.state!, micGain: null };
    setRadioState(harness.state);
    component = mount(TxPanel, { target });
    flushSync();
    target.querySelector<HTMLButtonElement>('.tx-button-grid > button:last-child')!.click();
    flushSync();
    const reasons = [...target.querySelectorAll('.tx-modal .tx-level-reason')]
      .map((paragraph) => paragraph.textContent);
    expect(reasons).toContain(t('core.settings.txLevels.disabledReason'));
  });

  it('links from the phone TX LEVELS dialog to the one inline microphone home', async () => {
    // The input-device picker renders only where the browser offers a device
    // list (jsdom has none): stub it before mount, like the picker tests do.
    const undo = offerInputDevices();
    try {
      await render('mobile');
      target.querySelector<HTMLButtonElement>('[aria-controls="m-chip-panel-tx"]')!.click();
      flushSync();
      target.querySelector<HTMLButtonElement>('.m-tx-settings-btn')!.click();
      flushSync();
      target.querySelector<HTMLButtonElement>('.tx-button-grid > button:last-child')!.click();
      flushSync();
      const dialog = target.querySelector('.tx-modal')!;
      expect(dialog.querySelectorAll('[data-testid="tx-mic-processing"], [data-testid="tx-input-device"]'))
        .toHaveLength(0);
      const link = dialog.querySelector<HTMLAnchorElement>('a.tx-audio-settings-link')!;
      expect(link.textContent).toBe(t('core.settings.txAudio.openLink'));
      expect(link.closest(markerSelector)).toBeNull();
      link.click();
      flushSync();
      expect(target.querySelector('.tx-modal')).toBeNull();
      // MOR-6325: unchanged on the phone — the mobile sheet owns its context
      // and moves focus to its own inline microphone home.
      expect(document.activeElement).toBe(target.querySelector('#settings-tx-audio'));
      for (const testId of ['tx-mic-processing', 'tx-input-device']) {
        expect(target.querySelectorAll(`[data-testid="${testId}"]`)).toHaveLength(1);
      }
    } finally {
      undo();
    }
  });

  it('groups the desktop Settings into a menu with one transmit home and returns focus', async () => {
    // The input-device picker renders only where the browser offers a device
    // list (jsdom has none): stub it before mount, like the picker tests do.
    const undo = offerInputDevices();
    try {
      await render('desktop-v2');
      const gear = target.querySelector<HTMLButtonElement>('.settings-btn')!;
      gear.focus();
      gear.click();
      flushSync();
      await tick();
      const dialog = target.querySelector<HTMLElement>('[data-testid="settings-dialog"]')!;
      // MOR-6325: Transmit first, then Appearance and tuning; the first item
      // is chosen on a plain open.
      expect([...dialog.querySelectorAll('[data-testid="settings-menu"] button')]
        .map((button) => button.textContent?.trim()))
        .toEqual([t('core.settings.section.transmit'), t('core.settings.section.appearance')]);
      const transmit = dialog.querySelector('[data-testid="settings-page-transmit"]')!;
      expect(dialog.querySelector('[data-testid="settings-menu"] button[aria-current="true"]')?.textContent?.trim())
        .toBe(t('core.settings.section.transmit'));
      for (const testId of ['tx-mic-processing', 'tx-input-device']) {
        const controls = target.querySelectorAll(`[data-testid="${testId}"]`);
        expect(controls).toHaveLength(1);
        expect(transmit.contains(controls[0]!)).toBe(true);
      }
      // Plain open: UiDialog autofocus lands on the first menu item.
      expect(document.activeElement).toBe(
        dialog.querySelector('[data-testid="settings-menu"] button'),
      );
      target.querySelector<HTMLElement>('[data-testid="ui-dialog-close"]')!.click();
      flushSync();
      // The return focus lands a microtask after unmount (the shared dialog
      // contract), not inside the click's flush.
      await tick();
      expect(target.querySelector('[data-testid="settings-dialog"]')).toBeNull();
      expect(document.activeElement).toBe(gear);
    } finally {
      undo();
    }
  });

  it('opens the one transmit home from the fallback TX LEVELS link', async () => {
    // MOR-5791 C1 P1-1: without a semantic deck the sidebar keeps TxPanel and
    // its LEVELS dialog links to Settings — the dialog must then mount exactly
    // one Transmit section holding both microphone controls. Derived from the
    // real desktop-v2 manifest, overriding ONLY the zone declarations, so the
    // probe differs from the shipped layout in exactly the dimension under
    // test (the semantic-desktop-migration probes use the same shape).
    const undo = offerInputDevices();
    try {
      const probe = 'tx-fallback-probe' as SkinId;
      if (!getLayout(probe)) {
        const manifest: LayoutManifest = {
          ...desktopV2Layout, id: probe, displayName: probe,
          zones: [{ id: 'rx-tx', surfaces: ['rxTx'] }],
          requiredSemanticSurfaces: ['rxTx'],
        };
        registerLayout(manifest);
      }
      const manifest = getLayout(probe)!;
      const plan = resolveSurfacePlan(manifest, readWorkspace({ version: 1 }).workspace);
      component = mount(HostedRadioLayoutFixture, { target,
        context: new Map([[SURFACE_PLAN_CONTEXT_KEY, () => plan]]), props: { skinId: probe } });
      flushSync();
      // Fallback proof: no semantic deck, the sidebar TX twin on screen.
      expect(target.querySelector('[data-testid="rx-tx-surface"]')).toBeNull();
      expect(target.querySelector('.tx-panel')).not.toBeNull();
      expect(target.querySelector('[data-testid="settings-page-transmit"]')).toBeNull();
      target.querySelector<HTMLButtonElement>('.tx-panel .tx-button-grid > button:last-child')!.click();
      flushSync();
      const dialog = target.querySelector('.tx-modal')!;
      const link = dialog.querySelector<HTMLAnchorElement>('a.tx-audio-settings-link')!;
      expect(link.textContent).toBe(t('core.settings.txAudio.openLink'));
      link.click();
      flushSync();
      // MOR-6325: the title focus lands a macrotask after UiDialog's own
      // autofocus, so the intent wins it.
      await new Promise((resolve) => setTimeout(resolve, 0));
      await tick();
      expect(target.querySelector('.tx-modal')).toBeNull();
      const transmit = target.querySelector('[data-testid="settings-page-transmit"]');
      expect(transmit).not.toBeNull();
      for (const testId of ['tx-mic-processing', 'tx-input-device']) {
        const controls = target.querySelectorAll(`[data-testid="${testId}"]`);
        expect(controls).toHaveLength(1);
        expect(transmit!.contains(controls[0])).toBe(true);
      }
      // Reachable: the tx-audio intent moves focus onto the Transmit title.
      expect(document.activeElement?.classList.contains('st-page-title')).toBe(true);
    } finally {
      undo();
    }
  });

  it('shows the dialog label override and the visible disabled reason the TX LEVELS presentation asks for', () => {
    const base = withTxAux(topologyFixtures['1/single']);
    const micGain: TxAuxField<number> = {
      ...base.txAux!.micGain, reading: { status: 'unknown' as const },
    };
    component = mount(TxAuxScalarHostFixture, { target, props: {
      view: { ...base, txAux: { ...base.txAux!, micGain } },
      tx: idleTx, presentation: 'independent',
      scalarPresentation: {
        form: 'hbar', showLabel: true, showValue: true, variant: 'hardware-illuminated',
        label: 'Mic Gain', showDisabledReason: true,
      },
    } });
    flushSync();
    const slot = target.querySelector('[data-slot="microphone"]')!;
    expect(slot.querySelector('.vc-label')?.textContent).toBe('Mic Gain');
    expect(slot.querySelector('.tx-aux-disabled-reason')?.textContent)
      .toBe(t('core.disabledReason.unobserved'));
  });

  it.each(['status', 'phone'] as const)('marks timeout Save from the %s entry point', async (host) => {
    await render(host === 'phone' ? 'mobile' : 'desktop-v2');
    if (host === 'phone') {
      target.querySelector<HTMLButtonElement>('[aria-controls="m-chip-panel-tx"]')!.click();
      flushSync();
      target.querySelector<HTMLButtonElement>('.m-tx-settings-btn')!.click();
    } else {
      target.querySelector<HTMLButtonElement>('[data-testid="managed-tot-trigger"]')!.click();
    }
    flushSync();
    assertCapability(target.querySelector('[data-testid="managed-tot-save"]'), TRANSMIT_CAPABILITIES.txTimeoutSave);
  });

  it.each([false, true])('a DOM guard leaves the power-off toggle usable (mobile=%s)', async (mobile) => {
    // The actual toggle must have no marker while it means OFF.
    setRadioPowerOn(true);
    await render(mobile ? 'mobile' : 'desktop-v2');
    if (mobile) {
      target.querySelector<HTMLButtonElement>('.m-settings-btn')!.click();
      flushSync();
    }
    const off = target.querySelector<HTMLButtonElement>('.power-toggle-btn')!;
    expect(off).not.toBeNull();
    for (const root of target.querySelectorAll(markerSelector)) {
      if (root instanceof HTMLButtonElement) root.disabled = true;
      for (const button of root.querySelectorAll<HTMLButtonElement>('button')) button.disabled = true;
    }
    expect(off.closest(markerSelector), NEVER_GUARDED.powerOff.reason).toBeNull();
    expect(off.disabled).toBe(false);
  });
});


describe('registry inventory harness cases', () => {
  it('marks split, copy and swap with a custom VFO renderer', async () => {
    vi.spyOn(componentKitActivation, 'getSelectedFiniteControlAppearance').mockReturnValue(finiteAppearance);
    await render('desktop-v2');
    for (const [field, capability] of [
      ['split', TRANSMIT_CAPABILITIES.split],
      ['equalize', TRANSMIT_CAPABILITIES.vfoTransfer],
      ['swap', TRANSMIT_CAPABILITIES.vfoTransfer],
    ] as const) {
      const controls = target.querySelectorAll(`.vfo-operation-instrument-seat[data-field="${field}"] button`);
      expect(controls.length, field).toBeGreaterThan(0);
      for (const control of controls) assertCapability(control, capability);
    }
    for (const field of ['dualWatch', 'activeReceiver']) {
      for (const control of target.querySelectorAll(`.vfo-operation-instrument-seat[data-field="${field}"] button`)) {
        expect(control.closest(markerSelector), field).toBeNull();
      }
    }
  });

  it('exercises split and VFO transfer in the desktop layout', async () => {
    await render('desktop-v2');
    assertCapability(target.querySelector('[data-vfo-split]'), TRANSMIT_CAPABILITIES.split);
    assertCapability(target.querySelector('[data-vfo-equalize]'), TRANSMIT_CAPABILITIES.vfoTransfer);
    assertCapability(target.querySelector('[data-vfo-swap]'), TRANSMIT_CAPABILITIES.vfoTransfer);
  });
});


describe('antenna renderer and wrapper styling', () => {
  it.each([false, true])('marks the TX antenna with either renderer (custom=%s)', (custom) => {
    component = mount(AntennaInstrumentHostFixture, { target, props: {
      view: withAntenna(topologyFixtures['1/single']), tx: idleTx,
      ...(custom ? { finiteAppearance } : {}),
    } });
    flushSync();
    const port = target.querySelector(custom ? '.rp-capability-renderer button' : '[data-testid="antenna-ports"] button');
    assertCapability(port, TRANSMIT_CAPABILITIES.txAntenna);
    assertIdentifiers();
  });

  it('preserves the desktop row flex rule for a wrapped renderer button', () => {
    const face = document.createElement('div');
    face.className = 'desktop-control-face';
    target.append(face);
    const panel = document.createElement('div');
    panel.className = 'semantic-control-panel';
    face.append(panel);
    component = mount(TxAuxScalarHostFixture, { target: panel, props: {
      view: withTxAux(topologyFixtures['1/single']), tx: idleTx, presentation: 'grouped',
      finiteAppearance, rendererContext: createFiniteRendererContext(),
    } });
    flushSync();
    const row = target.querySelector('.tx-aux-row')!;
    expect(row).not.toBeNull();
    const rule = desktopControlsCss.match(/([^{}]*\.rp-capability-renderer\s*>\s*button)\s*\{\s*flex:\s*1 1 0;/u);
    expect(rule).not.toBeNull();
    const button = row.querySelector('.rp-capability-renderer button');
    expect(button).not.toBeNull();
    expect(button!.matches(rule![1].trim())).toBe(true);
  });
});

it('every listed capability has a harness case', () => {
  const missing = Object.values(TRANSMIT_CAPABILITIES)
    .map(({ id }) => id).filter((id) => !seen.has(id));
  expect(missing, `Missing capability harness cases: ${missing.join(', ')}`).toEqual([]);
});

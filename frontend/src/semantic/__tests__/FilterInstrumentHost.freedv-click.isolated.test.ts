/**
 * MOR-7151: the FreeDV button must actually work. Clicking the rendered
 * FreeDV cell — the semantic mode row, the Standard grid, and the
 * choice-renderer seat — must send `set_digital_voice`, not just reach a
 * handler. These tests mount the host with the REAL `makeModeHandlers`
 * and a mocked transport, then assert on the wire intent.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';
import type { FiniteControlAppearance } from '../../primitives/control-instruments/control-instrument-renderer.svelte';
import { createFiniteRendererContext } from '../../primitives/control-instruments/control-instrument-renderer.svelte';
import FiniteControlRendererFixture from '../../primitives/control-instruments/__tests__/support/FiniteControlRendererFixture.svelte';
import type { FilterFiniteChoiceValue } from '../filter-instruments';
import { topologyFixtures, withModeFilter } from '../fixtures/topologies';
import type { RadioViewModel } from '../radio-view-model';
import FilterInstrumentHostFixture from './fixtures/FilterInstrumentHostFixture.svelte';
import { makeModeHandlers } from '$lib/runtime/commands/panel-commands';
import { getCommandLifecycles, resetCommandLifecycle } from '$lib/stores/commands.svelte';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';

const h = vi.hoisted(() => ({
  state: null as ServerState | null,
  caps: null as Capabilities | null,
  sendCommand: vi.fn((_name: string, _params: Record<string, unknown>, _id?: string) => true),
  setMuted: vi.fn(),
  setRxLive: vi.fn(),
  setRxVolume: vi.fn(),
  setVolume: vi.fn(),
  setAudioConfig: vi.fn(),
  setRxDigitalVoice: vi.fn(),
  getRxDigitalVoice: vi.fn(() => false),
}));

vi.mock('$lib/transport/ws-client', () => ({
  getControlSession: vi.fn(() => ({ state: 'connected', epoch: 31 })),
  onCommandDelivery: vi.fn(() => () => undefined),
  onControlSessionTransition: vi.fn(() => () => undefined),
  sendCommand: h.sendCommand,
}));

vi.mock('$lib/stores/radio.svelte', () => ({
  getActiveReceiver: vi.fn(() => (h.state ? (h.state.active === 'SUB' ? h.state.sub : h.state.main) : null)),
  getRadioState: vi.fn(() => h.state),
  isRadioFieldAvailable: vi.fn(() => h.state !== null),
  patchActiveReceiver: vi.fn(),
  patchRadioState: vi.fn(),
  patchReceiver: vi.fn(),
}));

vi.mock('$lib/state/field-status', () => ({
  getFieldStatus: vi.fn(() => ({ observed: true, freshness: 'fresh', availability: 'available' })),
  isFieldAvailable: vi.fn(() => h.state !== null),
  isFieldFreshlyObserved: vi.fn(() => h.state !== null),
}));

vi.mock('$lib/stores/capabilities.svelte', () => ({
  getCapabilities: vi.fn(() => h.caps),
  capabilitiesMatchGeneration: vi.fn(() => true),
  getControlRange: vi.fn(() => null),
  getKeyboardConfig: vi.fn(() => null),
}));

vi.mock('$lib/runtime/frontend-runtime', () => ({
  runtime: {
    get rxEnabled() { return false; },
    get audio() { return { volume: 100 }; },
    setMuted: h.setMuted,
    setRxLive: h.setRxLive,
    setRxVolume: h.setRxVolume,
    setVolume: h.setVolume,
  },
}));

vi.mock('$lib/audio/audio-manager', () => ({
  audioManager: {
    setAudioConfig: h.setAudioConfig,
    setRxDigitalVoice: h.setRxDigitalVoice,
    getRxDigitalVoice: h.getRxDigitalVoice,
  },
}));

vi.mock('$lib/stores/tuning.svelte', () => ({
  getTuningStep: vi.fn(() => 1_000),
}));

const appearance = {
  action: FiniteControlRendererFixture as FiniteControlAppearance<FilterFiniteChoiceValue>['action'],
  toggle: FiniteControlRendererFixture as FiniteControlAppearance<FilterFiniteChoiceValue>['toggle'],
  choice: FiniteControlRendererFixture as FiniteControlAppearance<FilterFiniteChoiceValue>['choice'],
} satisfies FiniteControlAppearance<FilterFiniteChoiceValue>;

function dvState(): ServerState {
  const receiver = {
    freqHz: 14_074_000,
    mode: 'USB',
    filter: 2,
  };
  return {
    active: 'MAIN',
    main: { ...receiver },
    sub: { ...receiver, freqHz: 7_100_000 },
  } as unknown as ServerState;
}

function dvCaps(): Capabilities {
  return {
    capabilities: ['digital_voice'],
    stateContractVersion: 1,
    providerGeneration: 31,
    receivers: 1,
    modes: ['USB', 'LSB', 'CW', 'RTTY', 'FM'],
  } as unknown as Capabilities;
}

function sentCalls(): Array<[string, Record<string, unknown>]> {
  return h.sendCommand.mock.calls.map(([name, params]) => [name, params]);
}

let target: HTMLDivElement;
beforeEach(() => {
  target = document.createElement('div');
  document.body.appendChild(target);
  h.state = dvState();
  h.caps = dvCaps();
  h.sendCommand.mockClear();
  h.setMuted.mockClear();
  h.setRxLive.mockClear();
  h.setRxDigitalVoice.mockClear();
});
afterEach(() => {
  target.remove();
  resetCommandLifecycle();
});

function mountHost(presentation: 'grouped' | 'standard', extra?: Record<string, unknown>) {
  const view: RadioViewModel = withModeFilter(topologyFixtures['1/single']);
  const props = proxy({
    view, presentation, digitalVoiceAvailable: true, digitalVoiceOn: false,
    onModeChange: makeModeHandlers().onModeChange,
    ...extra,
  });
  const component = mount(FilterInstrumentHostFixture, { target, props });
  flushSync();
  return component;
}

describe('FilterInstrumentHost FreeDV click sends the station switch (MOR-7151)', () => {
  it('semantic row: clicking FreeDV sends set_digital_voice', () => {
    const component = mountHost('grouped');
    const button = target.querySelector<HTMLButtonElement>('[data-testid="filter-mode-FreeDV"]')!;
    expect(button).not.toBeNull();
    expect(button.disabled).toBe(false);
    button.click();
    flushSync();
    expect(sentCalls()).toEqual([['set_digital_voice', { enabled: true, receiver: 0 }]]);
    expect(getCommandLifecycles()).toHaveLength(1);
    unmount(component);
  });

  it('Standard grid: clicking FreeDV sends set_digital_voice', () => {
    const component = mountHost('standard');
    const cell = target.querySelector('[data-testid="standard-mode-FreeDV"]')!;
    const button = cell.querySelector('button') as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    button.click();
    flushSync();
    expect(sentCalls()).toEqual([['set_digital_voice', { enabled: true, receiver: 0 }]]);
    expect(getCommandLifecycles()).toHaveLength(1);
    unmount(component);
  });

  it('choice-renderer seat: clicking FreeDV sends set_digital_voice', () => {
    const component = mountHost('grouped', {
      finiteAppearance: appearance, rendererContext: createFiniteRendererContext(),
    });
    const button = target.querySelector<HTMLButtonElement>('[data-testid="external-Mode-FreeDV"]')!;
    expect(button).not.toBeNull();
    expect(button.disabled).toBe(false);
    button.click();
    flushSync();
    expect(sentCalls()).toEqual([['set_digital_voice', { enabled: true, receiver: 0 }]]);
    expect(getCommandLifecycles()).toHaveLength(1);
    unmount(component);
  });
});

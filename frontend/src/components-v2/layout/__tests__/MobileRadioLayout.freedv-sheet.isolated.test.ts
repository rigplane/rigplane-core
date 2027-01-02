/**
 * MOR-7151: the mobile All-modes sheet's FreeDV button must actually work.
 * Clicking the rendered FreeDV cell must send `set_digital_voice`, not just
 * reach a handler. The layout mounts for real (children stubbed); only the
 * transport is faked, and the mode intents come from the REAL
 * `makeModeHandlers`, so the assertion pins the wire intent.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import type { ServerState } from '$lib/types/state';

// -- Child component stubs (same seam as the mobile component suite) --
vi.mock('../../../components/spectrum/SpectrumPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../display/FrequencyDisplay.svelte', async () => {
  const s = await import('./fixtures/FrequencyDisplayEcho.svelte');
  return { default: s.default };
});
vi.mock('../../meters/LinearSMeter.svelte', async () => {
  const s = await import('./fixtures/LinearSMeterEcho.svelte');
  return { default: s.default };
});
vi.mock('../controls/BandSelector.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/FilterPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/RxAudioPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/TxPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/DspPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/AgcPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/RfFrontEnd.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/RitXitPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/AntennaPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/ScanPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../panels/CwPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/DockMeterPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('./KeyboardHandler.svelte', () => ({ default: function S() { return {}; } }));
// NOTE: EssentialsPanel, BottomSheet and $lib/Button stay REAL — the
// All-modes sheet and its FreeDV key must render for the click below.
vi.mock('lucide-svelte', () => {
  const S = function () { return {}; };
  return { Settings: S, ChevronLeft: S, ChevronRight: S, ChevronsLeft: S, ChevronsRight: S, Mic: S, MicOff: S, Sliders: S, Radio: S };
});
vi.mock('../controls/value-control', () => ({
  ValueControl: function S() { return {}; },
  rawToPercentDisplay: vi.fn((v: number) => `${Math.round(v / 255 * 100)}%`),
}));
vi.mock('./vfo-layout-tokens', () => ({
  resolveVfoLayoutProfile: vi.fn(() => 'baseline'),
  vfoLayoutStyleVars: vi.fn(() => ''),
}));

// -- Store mocks --
const h = vi.hoisted(() => ({
  state: null as ServerState | null,
  sendCommand: vi.fn((_name: string, _params: Record<string, unknown>, _id?: string) => true),
  setRxDigitalVoice: vi.fn(),
  setMuted: vi.fn(),
}));
vi.mock('$lib/stores/radio.svelte', () => ({
  radio: { current: null as { active?: 'MAIN' | 'SUB' } | null },
  getActiveReceiver: vi.fn(() => null),
  getRadioState: vi.fn(() => h.state),
  subscribeRadioState: vi.fn((handler: (state: null) => void) => {
    handler(null);
    return () => {};
  }),
}));
vi.mock('$lib/state/field-status', () => ({
  getFieldStatus: vi.fn(() => ({ observed: true, freshness: 'fresh', availability: 'available' })),
  isFieldAvailable: vi.fn(() => h.state !== null),
  isFieldFreshlyObserved: vi.fn(() => h.state !== null),
}));
vi.mock('$lib/stores/connection.svelte', () => ({
  isLiveRadioAvailable: vi.fn(() => true),
  getConnectionStatus: vi.fn(() => ({ connected: false })),
  getWsConnected: vi.fn(() => false),
  hasEverConnected: vi.fn(() => false),
  isStale: vi.fn(() => false),
  getRadioPowerOn: vi.fn(() => null),
  isAudioConnected: vi.fn(() => false),
  getRadioLinkState: vi.fn(() => 'connected'),
  getRigConnected: vi.fn(() => true),
  getRadioReady: vi.fn(() => true),
  getRadioHealth: vi.fn(() => null),
}));
vi.mock('$lib/stores/audio.svelte', () => ({
  getAudioState: vi.fn(() => ({ volume: 50, muted: false, rxEnabled: false, txEnabled: false, micEnabled: false, bridgeRunning: false })),
  getRxAudioTargetSnapshot: vi.fn(() => Object.freeze({ muted: false, rxEnabled: false })),
  subscribeRxAudioTarget: vi.fn((handler: (target: { muted: boolean; rxEnabled: boolean }) => void) => {
    handler(Object.freeze({ muted: false, rxEnabled: false }));
    return () => {};
  }),
  setVolume: vi.fn(),
  setMuted: h.setMuted,
  setRxError: vi.fn(),
  toggleMute: vi.fn(),
}));
vi.mock('$lib/audio/audio-manager', () => ({
  audioManager: {
    onChange: () => () => {}, onTxAudioDied: () => () => {}, getAppliedAudioConfig: () => null,
    start: vi.fn(), stop: vi.fn(), setVolume: vi.fn(), toggleMute: vi.fn(), setOperatorNotifier: vi.fn(),
    setRxDigitalVoice: h.setRxDigitalVoice, getRxDigitalVoice: vi.fn(() => false),
    startRx: vi.fn(), stopRx: vi.fn(),
  },
}));
vi.mock('$lib/utils/tx-permit', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/utils/tx-permit')>(),
  getTxPermit: vi.fn(() => 'allowed'),
}));
vi.mock('$lib/stores/tuning.svelte', () => ({
  applyModeDefault: vi.fn(),
  getTuningStep: vi.fn(() => 1_000),
}));
vi.mock('$lib/stores/capabilities.svelte', () => ({
  hasTx: vi.fn(() => true), hasDualReceiver: vi.fn(() => false), hasAnyScope: vi.fn(() => false),
  hasSpectrum: vi.fn(() => false),
  getCapabilities: vi.fn(() => ({
    freqRanges: [], modes: [], filters: [], capabilities: ['digital_voice'],
  })),
  subscribeCapabilities: vi.fn(() => () => {}),
  capabilitiesMatchGeneration: vi.fn(() => true),
  getKeyboardConfig: vi.fn(() => null), setCapabilities: vi.fn(), hasCapability: vi.fn(() => false),
  vfoLabel: vi.fn((s: string) => s === 'A' ? 'MAIN' : 'SUB'),
  receiverLabel: vi.fn((id: 'MAIN' | 'SUB') => id), isAudioFftScope: vi.fn(() => false),
  hasAudioFft: vi.fn(() => false), getScopeSource: vi.fn(() => null), hasAudio: vi.fn(() => false),
  getSmeterCalibration: vi.fn(() => null), getSmeterRedline: vi.fn(() => null),
  getMeterCalibration: vi.fn(() => null), getMeterRedline: vi.fn(() => null),
  getControlRange: vi.fn(() => ({ min: 0, max: 255 })),
  getSupportedModes: vi.fn(() => ['USB', 'LSB', 'CW', 'AM', 'FM']),
  getSupportedFilters: vi.fn(() => ['FIL1', 'FIL2', 'FIL3']),
  getAttValues: vi.fn(() => [0, 10, 20]), getAttLabels: vi.fn(() => ({ 0: '0dB', 10: '10dB', 20: '20dB' })),
  getPreValues: vi.fn(() => [0, 1, 2]), getPreLabels: vi.fn(() => ({ 0: 'OFF', 1: 'PRE1', 2: 'PRE2' })),
  getAgcModes: vi.fn(() => [0, 1, 2, 3]),
  getAgcLabels: vi.fn(() => ({ 0: 'OFF', 1: 'FAST', 2: 'MID', 3: 'SLOW' })),
  getVfoScheme: vi.fn(() => 'ab'), getAntennaCount: vi.fn(() => 1),
}));

// -- Transport: everything real except the send seam --
vi.mock('$lib/transport/ws-client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/transport/ws-client')>();
  return {
    ...actual,
    getControlSession: vi.fn(() => ({ state: 'connected', epoch: 31 })),
    sendCommand: h.sendCommand,
  };
});

// -- TX host harness (PttFab stays real, like the component suite) --
const txHost = vi.hoisted(() => ({ current: undefined as unknown as ManagedAppTxController }));
vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => txHost.current,
}));

// NOTE: panel-commands and panel-adapters stay REAL on purpose: the sheet's
// press must travel the production path to the wire. The projections are
// pinned (the same fabricated-but-fixed rig as the component suite) so the
// sheet renders a known mode list.
vi.mock('$lib/runtime/props/panel-props', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/props/panel-props')>();
  const vfo = { freq: 14074000, mode: 'USB', filter: 'FIL1', sValue: 0, badges: {}, receiver: 'main', isActive: true };
  return {
    ...actual,
    toVfoProps: vi.fn(() => vfo), toVfoOpsProps: vi.fn(() => ({ split: false, dualWatch: false })),
    toMeterProps: vi.fn(() => ({ signal: 0, rfPower: 0, swr: 0, alc: 0, txActive: false, meterSource: 'S' })),
    toModeProps: vi.fn(() => ({ currentMode: 'USB', modes: ['USB', 'LSB', 'CW', 'AM', 'FM'], dataMode: 0 })),
    toFilterProps: vi.fn(() => ({ currentFilter: 1, filterLabels: ['FIL1', 'FIL2', 'FIL3'] })),
    toBandSelectorProps: vi.fn(() => ({ currentFreq: 14074000 })),
    toRxAudioProps: vi.fn(() => ({ afLevel: 0.5, monitorMode: 'local' })),
    toTxProps: vi.fn(() => ({ rfPower: 0.5, txActive: false, atuActive: false, atuTuning: false })),
    toRfFrontEndProps: vi.fn(() => ({ att: 0, preamp: 0, rfGain: 1 })),
    toAgcProps: vi.fn(() => ({ agcMode: 3 })), toRitXitProps: vi.fn(() => ({ ritOn: false, ritOffset: 0, xitOn: false, xitOffset: 0 })),
    toDspProps: vi.fn(() => ({ nr: false, nb: false, notch: false })), toCwProps: vi.fn(() => ({ speed: 20 })),
    toAntennaProps: vi.fn(() => ({ selected: 1 })),
    toScanProps: vi.fn(() => ({ scanning: false, scanType: 'off', scanResumeMode: 'time' })),
  };
});

import MobileRadioLayout from '../MobileRadioLayout.svelte';
import { resetCommandLifecycle } from '$lib/stores/commands.svelte';

function dvState(): ServerState {
  const receiver = { freqHz: 14_074_000, mode: 'USB', filter: 2 };
  return {
    active: 'MAIN',
    main: { ...receiver },
    sub: { ...receiver, freqHz: 7_100_000 },
  } as unknown as ServerState;
}

let tx: ManagedAppTxHarness;
let components: ReturnType<typeof mount>[] = [];

beforeEach(() => {
  components = [];
  Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 390 });
  Object.defineProperty(window, 'innerHeight', { writable: true, configurable: true, value: 844 });
  tx = new ManagedAppTxHarness();
  txHost.current = tx.controller;
  h.state = dvState();
  h.sendCommand.mockClear();
  h.setRxDigitalVoice.mockClear();
  h.setMuted.mockClear();
  resetCommandLifecycle();
});

afterEach(() => {
  components.forEach((c) => unmount(c));
  expect(tx.listenerCount()).toBe(0);
  document.body.innerHTML = '';
});

describe('MobileRadioLayout All-modes sheet FreeDV (MOR-7151)', () => {
  it('clicking FreeDV sends set_digital_voice', () => {
    const target = document.createElement('div');
    document.body.appendChild(target);
    components.push(mount(MobileRadioLayout, { target }));
    flushSync();
    const more = [...target.querySelectorAll('button')]
      .find((button) => button.textContent?.trim() === 'More…');
    expect(more).toBeDefined();
    (more as HTMLButtonElement).click();
    flushSync();
    const freedv = [...target.querySelectorAll('.m-mode-grid button')]
      .find((button) => button.textContent?.trim() === 'FreeDV');
    expect(freedv).toBeDefined();
    (freedv as HTMLButtonElement).click();
    flushSync();
    expect(h.sendCommand).toHaveBeenCalledWith(
      'set_digital_voice', { enabled: true, receiver: 0 }, expect.any(String),
    );
  });
});

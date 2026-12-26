/**
 * MOR-4876 — the legacy antenna panel is closed by the same check as the main
 * face (`antennaSwitchBlocks`). Real panel, adapters and command handlers; only
 * the transport, runtime, store and TX-authority seams are replaced.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import { controlTooltip } from '$lib/i18n/control-tooltip';

const h = vi.hoisted(() => ({
  state: null as unknown,
  caps: null as unknown,
  txController: null as ManagedAppTxController | null,
}));

vi.mock('$lib/transport/ws-client', () => ({ sendCommand: vi.fn() }));
vi.mock('$lib/stores/radio.svelte', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/stores/radio.svelte')>()),
  getRadioState: vi.fn(() => h.state as ServerState | null),
}));
vi.mock('$lib/stores/capabilities.svelte', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/stores/capabilities.svelte')>()),
  getCapabilities: vi.fn(() => h.caps as Capabilities | null),
}));
vi.mock('$lib/runtime/commands/radio-intents', async () => {
  const { sendCommand } = await import('$lib/transport/ws-client');
  return { dispatchRadioIntent: ({ name, params }: { name: string; params: Record<string, unknown> }) => sendCommand(name, params) };
});
vi.mock('$lib/runtime/frontend-runtime', () => ({
  runtime: {
    get state() { return h.state; },
    get caps() { return h.caps; },
  },
  presentationResources: {},
}));
vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => h.txController,
}));

import { sendCommand } from '$lib/transport/ws-client';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import { setLocale } from '$lib/i18n';
import { antennaBlockedTitle } from '../../../semantic/AntennaInstrumentHost.svelte';
import AntennaPanel from '../AntennaPanel.svelte';

const fresh = { storePath: 'x', observed: true, freshness: 'fresh', availability: 'available' };

function liveState(over: Partial<ServerState> = {}): ServerState {
  return {
    providerGeneration: 1,
    active: 'MAIN', ptt: false,
    txAntenna: 1, rxAntenna1: false, rxAntenna2: false, tunerStatus: 0,
    ...over,
    fieldStatus: Object.fromEntries(
      ['active', 'txAntenna', 'rxAntenna1', 'rxAntenna2', 'tunerStatus'].map((p) => [p, fresh]),
    ),
  } as unknown as ServerState;
}

const caps = {
  providerGeneration: 1,
  model: 'fixture', scope: false, audio: false, tx: true,
  capabilities: ['tx', 'rx_antenna', 'tuner'], antennas: 2,
  receivers: 1, vfoScheme: 'ab', freqRanges: [], modes: [], filters: [],
  txBands: [{ start: 14000000, end: 14350000, name: '20m' }],
  scopeSource: null, audioFftAvailable: false,
} as unknown as Capabilities;

let component: ReturnType<typeof mount> | null = null;
let txHarness: ManagedAppTxHarness;

beforeEach(() => {
  setLocale('en-US');
  vi.mocked(sendCommand).mockClear();
  h.state = liveState();
  h.caps = caps;
  txHarness = new ManagedAppTxHarness();
  h.txController = txHarness.controller;
});

afterEach(() => {
  if (component) unmount(component);
  component = null;
  document.body.innerHTML = '';
});

function render(): void {
  component = mount(AntennaPanel, { target: document.body });
  flushSync();
}

function key(label: string): HTMLButtonElement {
  const found = [...document.body.querySelectorAll('button')].find(
    (b) => b.textContent?.trim() === label,
  );
  if (!found) throw new Error(`no ${label} key`);
  return found;
}

const KEYS = ['ANT1', 'ANT2', 'RX ANT'];
const tooltipFor = (label: string, reason?: string) =>
  controlTooltip(label === 'RX ANT' ? 'rxAntenna' : 'txAntenna', reason);

describe('AntennaPanel transmit gate (MOR-4876)', () => {
  it('sends one command per press on a receiving radio', () => {
    render();
    for (const label of KEYS) {
      expect(key(label).disabled).toBe(false);
      expect(key(label).getAttribute('title')).toBe(tooltipFor(label));
      vi.mocked(sendCommand).mockClear();
      key(label).click();
      expect(sendCommand, label).toHaveBeenCalledTimes(1);
    }
  });

  it.each([
    ['keyed at the radio', { intent: 'rx', observedPtt: 'on' }, ['radio-transmitting']],
    ['keyed by the app', { intent: 'transmit', observedPtt: 'on' }, ['tx-busy', 'radio-transmitting']],
    ['RF state unconfirmed', { observedPtt: 'unknown' }, ['rf-state-unknown']],
  ] as const)('sends nothing while the radio is %s', (_name, snapshot, blocks) => {
    render();
    txHarness.emitServerSnapshot(snapshot);
    flushSync();
    for (const label of KEYS) {
      expect(key(label).disabled, label).toBe(true);
      expect(key(label).getAttribute('title'), label)
        .toBe(tooltipFor(label, antennaBlockedTitle(blocks)));
      key(label).click();
    }
    expect(sendCommand).not.toHaveBeenCalled();

    txHarness.emitServerSnapshot({ intent: 'rx', observedPtt: 'off' });
    flushSync();
    for (const label of KEYS) expect(key(label).disabled, label).toBe(false);
  });

  it('sends nothing while the tuner is tuning', () => {
    h.state = liveState({ tunerStatus: 2 });
    render();
    for (const label of KEYS) {
      expect(key(label).disabled, label).toBe(true);
      expect(key(label).getAttribute('title'), label)
        .toBe(tooltipFor(label, antennaBlockedTitle(['tuner-not-ready'])));
      key(label).click();
    }
    expect(sendCommand).not.toHaveBeenCalled();
  });

  it('releases its TX subscription on unmount', () => {
    render();
    unmount(component!);
    component = null;
    expect(txHarness.listenerCount()).toBe(0);
  });
});

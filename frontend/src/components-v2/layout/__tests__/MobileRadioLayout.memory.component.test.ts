/**
 * MOR-6204 — the phone layout's MEMORY chip opens the Memory window
 * directly. The chip is a dialog chip: selecting it never changes the
 * selected tab (there is no memory page any more), so closing the window
 * leaves the operator on the previous tab, and focus returns to the chip
 * that opened the window.
 *
 * The desktop hosts the semantic Memory instrument UNCONDITIONALLY —
 * `memory_read` gates only the radio place inside the window
 * (`memoryReadable` in SemanticRadioSurfaces), while the local catalogue
 * works on every radio. The chip opens the same window on every radio.
 * These tests pin, through the REAL MobileRadioLayout:
 *   1. a radio WITHOUT `memory_read` (the reporter's IC-7300 shape) still
 *      shows the MEMORY chip; selecting it opens the shared dialog directly,
 *      the previous tab stays selected, no `/api/v1/memories` fetch happens,
 *      and closing the window returns focus to the chip;
 *   2. a radio WITH `memory_read` loads the book through the REAL handler
 *      seam once the window opens (panel-commands
 *      `makeMemoryHandlers().fetchPage` → `runtime.fetchMemoryPage` →
 *      http-client), replaying the golden page
 *      `tests/fixtures/ic705-memory-page.json`. The Python half of that
 *      seam is pinned against the same golden page by
 *      `tests/test_memory_list_api.py::test_memories_endpoint_serves_a_page_with_the_profile_bounds`.
 *
 * Harness doctrine: the radio/connection/capabilities stores, the runtime
 * singleton, the panel projections and the command handlers are all REAL —
 * driven by the producer-built fixtures (FTX1_CAPABILITIES,
 * `persistMemoryChannels`) instead of shaped fakes. Remaining doubles are
 * presentation stubs (panels/displays) or typed against their producer
 * modules (`satisfies` on the real export types), so a wrong field fails
 * type checking. The mount carries the App-resolved surface plan for the
 * mobile manifest (mountMobileWithAppPlan) so `zoned()` answers exactly as
 * in production.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';

// -- Child component stubs (presentation doubles only) --
// Mock specifiers resolve relative to THIS file, so panels/controls the
// layout imports one level up need two levels from __tests__ — the
// sibling suite's one-level panel mocks resolve nowhere and mock nothing
// (empirically: the real AgcPanel mounts when a sheet opens).
vi.mock('../../../components/spectrum/SpectrumPanel.svelte', async () => {
  const s = await import('./SpectrumPanelStub.svelte');
  return { default: s.default };
});
vi.mock('../../display/FrequencyDisplay.svelte', async () => {
  const s = await import('./fixtures/FrequencyDisplayEcho.svelte');
  return { default: s.default };
});
vi.mock('../../meters/LinearSMeter.svelte', async () => {
  const s = await import('./fixtures/LinearSMeterEcho.svelte');
  return { default: s.default };
});
vi.mock('../../controls/BandSelector.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/FilterPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/RxAudioPanel.svelte', () => ({ default: function S() { return {}; } }));
// TxPanel stays stubbed: it is a lease source in its own right (MOR-1011) and
// mounting the real one inside the TX-settings sheet would put a second
// recognizer on the same controller, which is not what these tests are about.
vi.mock('../../panels/TxPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/DspPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/AgcPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/RfFrontEnd.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/RitXitPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/AntennaPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/ScanPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/CwPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/DockMeterPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/EssentialsPanel.svelte', () => ({ default: function S() { return {}; } }));

// -- Typed doubles against the producer modules --
vi.mock('$lib/audio/audio-manager', () => ({
  audioManager: {
    // Only producer-defined AudioManager methods the mounted subtree
    // actually calls: the frontend-runtime constructor injects
    // setOperatorNotifier, and the runtime.audioRouting getter reads
    // getAppliedAudioConfig behind the onChange subscriber.
    onChange: () => () => {}, getAppliedAudioConfig: () => null,
    setOperatorNotifier: vi.fn(),
  } satisfies Partial<(typeof import('$lib/audio/audio-manager'))['audioManager']>,
}));
vi.mock('$lib/stores/audio.svelte', () => ({
  getAudioState: vi.fn(() => ({
    volume: 50, muted: false, rxEnabled: false, txEnabled: false,
    micEnabled: false, bridgeRunning: false,
    rxError: false, txError: false, txCodecFallback: false, rxAttemptFailed: false,
  })),
  getRxAudioTargetSnapshot: vi.fn(() => Object.freeze({ muted: false, rxEnabled: false })),
  subscribeRxAudioTarget: vi.fn((handler: (target: { muted: boolean; rxEnabled: boolean }) => void) => {
    handler(Object.freeze({ muted: false, rxEnabled: false }));
    return () => {};
  }),
} satisfies { [K in keyof typeof import('$lib/stores/audio.svelte')]?: (typeof import('$lib/stores/audio.svelte'))[K] }));
vi.mock('$lib/transport/ws-client', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/transport/ws-client')>(),
  sendCommand: vi.fn<(typeof import('$lib/transport/ws-client'))['sendCommand']>(() => true),
  // MOR-6204: the radio book is bound to the control session — the window
  // reads only while a session is connected, so these tests drive one.
  getControlSession: () => ({ state: 'connected', epoch: 1 }),
  onControlSessionTransition: () => () => {},
}));
vi.mock('$lib/utils/tx-permit', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/utils/tx-permit')>(),
  getTxPermit: vi.fn<(typeof import('$lib/utils/tx-permit'))['getTxPermit']>(() => 'allowed'),
}));

const txHost = vi.hoisted(() => ({ current: undefined as unknown as ManagedAppTxController }));
vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => txHost.current,
}));

import MobileRadioLayout from '../MobileRadioLayout.svelte';
import { validateCapabilities, type Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { MemoryPageDto } from '$lib/types/memory-list';
import { sendCommand } from '$lib/transport/ws-client';
import goldens from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';
import { FTX1_CAPABILITIES } from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';
import ic705MemoryPage from '../../../../../tests/fixtures/ic705-memory-page.json';
// The REAL stores under test: capabilities drive SemanticRadioSurfaces'
// `memoryReadable` gate.
import { setCapabilities, clearCapabilities } from '$lib/stores/capabilities.svelte';
import { setRadioPowerOn } from '$lib/stores/connection.svelte';
import { resetRadioState, setRadioState } from '$lib/stores/radio.svelte';
import { resetMemoryStepForTests } from '$lib/runtime/commands/panel-commands';
import { closeMemoryWindow } from '$lib/runtime/memory-window-state.svelte';
import { resetCommandLifecycle } from '$lib/stores/commands.svelte';
import { persistMemoryChannels } from '../../../semantic/memory-channels';
import { mobileLayout } from '../../../presentation/layouts/declarations';
import { readWorkspace } from '../../../presentation/workspace/contract';
import {
  resolveSurfacePlan, SURFACE_PLAN_CONTEXT_KEY,
} from '../../../presentation/workspace/resolution';

let tx: ManagedAppTxHarness;
let components: ReturnType<typeof mount>[] = [];

/** The fixture radio plus the one varied fact: its capability list. */
function capsWith(extra: string[] = []): Capabilities {
  return {
    ...FTX1_CAPABILITIES,
    capabilities: [...(FTX1_CAPABILITIES.capabilities ?? []), ...extra],
  };
}

function setViewport(landscape: boolean) {
  Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: landscape ? 844 : 390 });
  Object.defineProperty(window, 'innerHeight', { writable: true, configurable: true, value: landscape ? 390 : 844 });
}

/** The App mount: the phone layout with the surface plan App resolves for
 *  the active mobile manifest provided through the workspace context (the
 *  MOR-2895 seam — without it `zoned()` cannot answer as in production). */
function mountMobileWithAppPlan(): HTMLElement {
  const plan = resolveSurfacePlan(mobileLayout, readWorkspace({ version: 1 }).workspace);
  const t = document.createElement('div');
  document.body.appendChild(t);
  components.push(mount(MobileRadioLayout, {
    target: t,
    context: new Map([[SURFACE_PLAN_CONTEXT_KEY, () => plan]]),
  }));
  flushSync();
  return t;
}

function chipByLabel(host: HTMLElement, label: string): HTMLButtonElement | undefined {
  return Array.from(host.querySelectorAll<HTMLButtonElement>('.m-chip'))
    .find((chip) => chip.textContent?.trim() === label);
}

/** Flushes the memory page fetch and the controller's state publications. */
async function settleList(): Promise<void> {
  for (let turn = 0; turn < 50; turn++) { await Promise.resolve(); flushSync(); }
}

/**
 * MOR-6204: `vi.waitFor` polls on a 1 s wall clock, which the full suite
 * under load starves while the book's reply is still a few microtasks away
 * (the MOR-5212 pattern). Drive the microtask queue instead: the wait ends
 * when `check` holds, not when a wall-clock budget does.
 */
async function untilSettled(check: () => boolean, what: string): Promise<void> {
  for (let turn = 0; turn < 1_000; turn++) {
    await Promise.resolve();
    flushSync();
    if (check()) return;
  }
  expect(check(), `${what} (1_000 microtask turns)`).toBe(true);
}

beforeEach(() => {
  components = [];
  closeMemoryWindow();
  setViewport(false);
  tx = new ManagedAppTxHarness();
  txHost.current = tx.controller;
  resetRadioState();
  resetCommandLifecycle();
  resetMemoryStepForTests();
  setCapabilities(capsWith());
  setRadioPowerOn(null);
  localStorage.clear();
});

afterEach(() => {
  components.forEach((c) => unmount(c));
  expect(tx.listenerCount()).toBe(0);
  vi.unstubAllGlobals();
  clearCapabilities();
  document.body.innerHTML = '';
  localStorage.clear();
});

describe('MOR-6204 — the phone MEMORY chip opens the window directly', () => {
  it('a radio WITHOUT memory_read (the reporter’s IC-7300 shape): the chip opens the window, the tab never changes, focus returns to the chip', async () => {
    // IC-7300: rigs/ic7300.toml declares no `memory_read` (the 1A 00 read
    // reply is undocumented), but the window still opens on every radio.
    setCapabilities(capsWith());
    persistMemoryChannels(new Map([[5, { freq: 14_074_000, mode: 'USB', name: '' }]]));
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    const host = mountMobileWithAppPlan();

    const chip = chipByLabel(host, 'MEMORY');
    expect(chip, 'the MEMORY chip on a radio without memory_read (the desktop rule)').toBeDefined();
    // A dialog chip, not a tab: never selected, no panel it controls.
    expect(chip!.getAttribute('aria-haspopup')).toBe('dialog');
    expect(chip!.getAttribute('aria-selected')).toBeNull();
    expect(chip!.getAttribute('aria-controls')).toBeNull();
    chip!.click();
    flushSync();
    await settleList();

    // The window opened directly — no intermediate page, no opener button.
    const dialog = host.querySelector('[role="dialog"]');
    expect(dialog, 'the chip opens the shared memory dialog directly').not.toBeNull();
    expect(host.querySelector('[data-testid="memory-open"]'), 'the dead memory page is gone').toBeNull();
    expect(host.querySelector('#m-chip-panel-memory')).toBeNull();
    // …and the previous tab is still the selected one.
    const essentials = chipByLabel(host, 'ESSENTIALS');
    expect(essentials?.getAttribute('aria-selected'), 'the selected tab does not change').toBe('true');
    // No memory_read: the radio-side list stays unfetched…
    expect(fetchMock).not.toHaveBeenCalled();
    // …while the catalogue channel is right there in the window: this radio
    // has no memory features at all, so the window opens on the RigPlane
    // place with no tabs.
    expect(dialog!.querySelector('[data-testid="memory-window"]')).not.toBeNull();
    expect(dialog!.querySelector('[data-testid="mw-row-local/5"]')).not.toBeNull();
    expect(dialog!.querySelector('[data-testid="mw-place-local"]')).toBeNull();

    // Closing the window returns focus to the chip that opened it.
    closeMemoryWindow();
    flushSync();
    await settleList();
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(document.activeElement, 'focus returns to the MEMORY chip').toBe(chip);
  });

  it('a memory_read radio loads the book through the real handler seam once the chip opens the window', async () => {
    setCapabilities(capsWith(['memory_read']));
    const requests: URL[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), 'http://localhost');
      expect(url.pathname).toBe('/api/v1/memories');
      requests.push(url);
      return { ok: true, status: 200, json: async () => ic705MemoryPage as MemoryPageDto } as Response;
    }));
    const host = mountMobileWithAppPlan();

    // The book loads only for the open window, not for the bar alone.
    await settleList();
    expect(requests).toHaveLength(0);

    const chip = chipByLabel(host, 'MEMORY');
    expect(chip, 'the MEMORY chip on a memory_read radio').toBeDefined();
    chip!.click();
    flushSync();
    const dialog = host.querySelector('[role="dialog"]');
    expect(dialog, 'the shared memory dialog').not.toBeNull();
    // The first request names the default group and the page size; the window
    // then reads on through the same seam (panel-commands
    // `makeMemoryHandlers().fetchPage` → `runtime.fetchMemoryPage` →
    // http-client — the desktop's exact path).
    await untilSettled(() => requests.length > 0, 'the first page request');
    expect(Object.fromEntries(requests[0].searchParams)).toEqual({ count: '25' });
    await untilSettled(
      () => dialog!.querySelector('[data-testid="mw-row-radio/0/4"]') !== null,
      'the TEST RPT row',
    );
  });
});

// ── MOR-5860: in memory mode the tuning arrows step the memory channel ──
// The owner's FTX-1 answers `?;` to the `FA` the arrows used to send in
// memory mode. The channel bounds are the ones the real
// `/api/v1/capabilities` handler serves for rigs/ftx1.toml (channels
// 1-99), carried by the state-wire goldens and kept equal to the handler by
// tests/test_memory_capability.py; the state is the golden's fully observed
// FTX-1 with the memory-mode facts laid over it.
const ftx1Golden = (goldens as unknown as Record<string, {
  capabilities: Record<string, unknown>;
  allObserved: { data: ServerState };
}>)['FTX-1'];

/** The FTX-1 on `channel`, in memory mode or (channel null) in VFO mode. */
function useTuningSource(channel: number | null): void {
  expect(setCapabilities({
    ...capsWith(),
    memory: validateCapabilities(ftx1Golden.capabilities).memory,
  })).toBe(true);
  resetRadioState();
  expect(setRadioState({
    ...ftx1Golden.allObserved.data,
    tuningSource: channel === null ? 'vfo' : 'memory',
    memoryChannel: channel,
  })).toBe(true);
}

/** What left the page through `sendCommand` since `from`. */
function sentSince(from: number): Array<[string, Record<string, unknown>]> {
  return vi.mocked(sendCommand).mock.calls.slice(from).map(
    ([name, params]): [string, Record<string, unknown>] => [name, params ?? {}],
  );
}

// Tuning strip button order: [-10, -1, +1, +10]
const ARROW_DOWN = 1;
const ARROW_UP = 2;

function pressArrow(arrow: number): Array<[string, Record<string, unknown>]> {
  const host = mountMobileWithAppPlan();
  const before = vi.mocked(sendCommand).mock.calls.length;
  host.querySelectorAll<HTMLButtonElement>('.m-tune-btn')[arrow].click();
  flushSync();
  return sentSince(before);
}

describe('MOR-5860 — in memory mode the tuning arrows step the memory channel', () => {
  it('a +1 arrow press recalls channel N+1 through set_memory_mode and sends no set_freq', () => {
    useTuningSource(7);
    expect(pressArrow(ARROW_UP)).toEqual([['set_memory_mode', { channel: 8, group: 0 }]]);
  });

  it('a −1 arrow press recalls channel N-1 through set_memory_mode and sends no set_freq', () => {
    useTuningSource(7);
    expect(pressArrow(ARROW_DOWN)).toEqual([['set_memory_mode', { channel: 6, group: 0 }]]);
  });

  it('the channel list is a ring: up from the last channel recalls the first', () => {
    useTuningSource(99);
    expect(pressArrow(ARROW_UP)).toEqual([['set_memory_mode', { channel: 1, group: 0 }]]);
  });

  it('the channel list is a ring: down from the first channel recalls the last', () => {
    useTuningSource(1);
    expect(pressArrow(ARROW_DOWN)).toEqual([['set_memory_mode', { channel: 99, group: 0 }]]);
  });

  it('in VFO mode the same arrow is the frequency step it always was', () => {
    useTuningSource(null);
    expect(pressArrow(ARROW_UP)).toEqual([['set_freq', { freq: 1_826_000, receiver: 0 }]]);
  });
});

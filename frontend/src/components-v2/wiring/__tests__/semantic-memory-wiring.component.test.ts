/**
 * MOR-6204 (Memory window) — the new window wired into
 * `SemanticRadioSurfaces` and mounted on the `desktop-v2` zone.
 *
 * Unlike every other family in this file's siblings, `memory` carries no
 * MOR-1262 RadioViewModel group: the window's radio place is fed from
 * observed runtime state and its local place from the browser catalogue,
 * tuned through the SAME panel-adapters singleton the old panel used, not
 * a second instance.
 *
 * This file proves what only the composed tree can prove:
 *   (a) desktop-v2 mounts exactly one Memory button, inside the declared
 *       `memory` zone, with zero sidebar twins.
 *   (b) tuning a catalogue channel sets the VFO frequency and mode through
 *       the real command path, per channel.
 *   (d) the button unmounts on a layout that declares no `memory` zone (the
 *       sidebar opener takes over there), and remounts exactly once
 *       switching back.
 *   (e) radio-book acquisition and recall use the real controller, HTTP
 *       client and memory intent handlers. The shared reply is checked by
 *       tests/test_memory_list_api.py::
 *       test_memories_endpoint_serves_a_page_with_the_profile_bounds.
 *   (f) the zone shows a Memory button, not the list; the window opens in
 *       the shared dialog (keyboard, Escape, backdrop), and a recall from
 *       the dialog reaches the real command path.
 *   (g) MOR-5724: a Recall from a radio row sends the frame the server
 *       recalls with. The frame comes from `tests/fixtures/memory-recall-
 *       click-wire.json`, which `tests/test_memory_recall.py` sends through
 *       the real WebServer to the radio and checks against the bytes on the
 *       wire — the same row, read by both sides of that seam.
 *   (h) a new provider generation closes open Store and Clear dialogs.
 *
 * Isolated pool by name (`*.component.test.ts`), per the MOR-1272 doctrine.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { validateCapabilities, type Capabilities, type MemoryCapability } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { MemoryPageDto } from '$lib/types/memory-list';
import ic705MemoryPage from '../../../../../tests/fixtures/ic705-memory-page.json';
import recallClickWire from '../../../../../tests/fixtures/memory-recall-click-wire.json';
import goldens from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';
import type { CommandDeliveryEvent, ControlSessionTransition } from '$lib/transport/ws-client';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import type { RxAudioTargetSnapshot } from '$lib/stores/audio.svelte';

const h = vi.hoisted(() => ({
  state: null as unknown,
  authoritySubscribers: new Set<(next: {
    state: unknown; caps: unknown; session: ControlSessionTransition;
    rxAudioTarget: RxAudioTargetSnapshot;
  }) => void>(),
  audio: { muted: false, rxEnabled: true, volume: 42 },
  audioConnected: true,
  rxEnabled: true,
  txController: null as ManagedAppTxController | null,
  session: { state: 'connected' as ControlSessionTransition['state'], epoch: 1 },
  sessionSubscriber: undefined as ((event: ControlSessionTransition) => void) | undefined,
  delivery: undefined as ((event: CommandDeliveryEvent) => void) | undefined,
  transition: undefined as ((event: ControlSessionTransition) => void) | undefined,
}));

vi.mock('$lib/transport/ws-client', () => ({
  sendCommand: vi.fn(() => true),
  getControlSession: () => h.session,
  onCommandDelivery: vi.fn((handler: (event: CommandDeliveryEvent) => void) => {
    h.delivery = handler;
    return () => { if (h.delivery === handler) h.delivery = undefined; };
  }),
  onControlSessionTransition: vi.fn((handler: (event: ControlSessionTransition) => void) => {
    h.transition = handler;
    return () => { if (h.transition === handler) h.transition = undefined; };
  }),
}));
vi.mock('$lib/audio/audio-manager', () => ({
  audioManager: {
    get rxEnabled() { return h.rxEnabled; },
    startRx: vi.fn(), stopRx: vi.fn(), setRxVolume: vi.fn(), setAudioConfig: vi.fn(),
    onTxAudioDied: () => () => {},
  },
}));
vi.mock('$lib/runtime/frontend-runtime', async () => ({
  runtime: {
    fetchMemoryPage: (await import('$lib/transport/http-client')).fetchMemoryPage,
    onTxAudioDied: () => () => {},
    get state() { return h.state; },
    get caps() { return getCapabilities(); },
    get controlSession() { return h.session; },
    subscribeControlSession(handler: (event: ControlSessionTransition) => void) {
      h.sessionSubscriber = handler;
      return () => { if (h.sessionSubscriber === handler) h.sessionSubscriber = undefined; };
    },
    subscribeControlAuthority(handler: (typeof h.authoritySubscribers extends Set<infer T> ? T : never)) {
      h.authoritySubscribers.add(handler);
      handler({
        state: h.state, caps: getCapabilities(), session: h.session,
        rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
      });
      return () => { h.authoritySubscribers.delete(handler); };
    },
    get audio() { return h.audio; },
    get connectionAudio() { return h.audioConnected; },
    get rxEnabled() { return h.rxEnabled; },
    setVolume: vi.fn(), setMuted: vi.fn(), setRxLive: vi.fn(), setRxVolume: vi.fn(),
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
  getManagedAppTxController: () => {
    if (!h.txController) throw new Error('managed TX harness is not installed');
    return h.txController;
  },
}));
vi.mock('$lib/runtime/adapters/mod-input-tx-guard.svelte', () => ({
  deriveModInputTxGuardProps: () => ({ visible: false, sourceLabel: 'LAN' }),
  getModInputTxGuardHandlers: () => ({ onSetLan: vi.fn(), onDismiss: vi.fn() }),
}));

import { sendCommand } from '$lib/transport/ws-client';
import { closeMemoryWindow } from '$lib/runtime/memory-window-state.svelte';
import { resetRadioState, setRadioState } from '$lib/stores/radio.svelte';
import { getCapabilities, setCapabilities } from '$lib/stores/capabilities.svelte';
import { setControlConnected, setRadioHealth, setRadioReady, setRigConnected } from '$lib/stores/connection.svelte';
import { memoryTagLeave } from '$lib/runtime/adapters/panel-adapters';
import { MEMORY_TAG_LEAVE_CONTEXT_KEY } from '../../../primitives/memory-tag/memory-tag';
import { persistMemoryChannels } from '../../../semantic/memory-channels';
import HostedRadioLayoutFixture from '../../layout/__tests__/fixtures/HostedRadioLayoutFixture.svelte';
import { desktopV2Layout, sdrTestLayout } from '../../../presentation/layouts/declarations';
import { readWorkspace } from '../../../presentation/workspace/contract';
import { resolveSurfacePlan, SURFACE_PLAN_CONTEXT_KEY } from '../../../presentation/workspace/resolution';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';

/**
 * A dual-receiver radio with a fully observed MAIN receiver — the shape
 * `currentA03cContext()`/`knownA03cReceiver()` (`panel-commands.ts`) and
 * `relativeVfoIdentityUnknown()` (`panel-props.ts`) both need to answer
 * "identity known, MAIN readable" for both the facts and the command
 * authority. `main`/`connection`/`txTarget` follow `isValidServerState`'s
 * real contract (`$lib/stores/radio.svelte.ts`) — the REAL `setRadioState`
 * is used here, unlike `memory-command-authority.isolated.test.ts`, which
 * mocks the store and so does not need it.
 */
const fresh = {
  storePath: 'x', observed: true, freshness: 'fresh', availability: 'available',
  lastObservedMonotonic: 10,
} as const;
const slot = (freqHz: number, mode: string) => ({ freqHz, mode, filterNum: 1, dataMode: 0 });
function liveState(): ServerState {
  const paths = ['active'];
  for (const rx of ['main', 'sub']) {
    paths.push(`${rx}.freqHz`, `${rx}.mode`, `${rx}.filter`, `${rx}.activeSlot`);
    for (const v of ['vfoA', 'vfoB']) paths.push(`${rx}.${v}.freqHz`, `${rx}.${v}.mode`, `${rx}.${v}.filterNum`);
  }
  const receiver = (hz: number) => ({
    ...slot(hz, 'USB'), vfoA: slot(hz, 'USB'), vfoB: slot(hz + 50_000, 'USB'), activeSlot: 'A',
    filter: 1, sMeter: 0, att: 0, preamp: 0, nb: false, nr: false, afLevel: 0, rfGain: 0, squelch: 0,
  });
  return {
    revision: 1, stateRevision: 1, freshnessRevision: 1, observationSeq: 1,
    updatedAt: '2026-09-07T00:00:00Z', tunerStatus: 0,
    active: 'MAIN', split: false, dualWatch: false, ptt: false,
    stateContractVersion: 1, providerGeneration: 0,
    txTarget: { status: 'known', receiver: 'MAIN', slot: 'A', frequencyHz: 14_074_000 },
    main: receiver(14_074_000), sub: receiver(14_100_000),
    connection: { rigConnected: true, radioReady: true, controlConnected: true },
    fieldStatus: Object.fromEntries(paths.map((p) => [p, fresh])),
  } as unknown as ServerState;
}
const liveCaps = (): Capabilities => ({
  model: 'fixture', scope: false, audio: false, tx: true, stateContractVersion: 1, providerGeneration: 0,
  capabilities: ['dual_rx'], receivers: 2, vfoScheme: 'main_sub', freqRanges: [],
  modes: ['USB'], filters: ['FIL1'],
  audioConfig: { sampleRate: 48000, channels: 1, codecs: ['pcm16'] },
  webrtc: { available: false, enabled: false }, txBands: [], scopeSource: null, audioFftAvailable: false,
} as unknown as Capabilities);

let target: HTMLDivElement;
let component: ReturnType<typeof mount> | null = null;
let txHarness: ManagedAppTxHarness;

function useState(state: ServerState, caps: Capabilities): void {
  h.state = state;
  resetRadioState();
  setRadioState(state);
  setCapabilities(caps);
  // MOR-6203: the window's liveness reads the shared transport gate
  // (`isLiveRadioAvailable`), not the mocked `h.state` — drive it through
  // the connection store's own setters so a "connected radio" is live.
  const connection = (state as unknown as {
    connection?: { rigConnected?: unknown; radioReady?: unknown; controlConnected?: unknown };
  }).connection;
  setRigConnected(connection?.rigConnected === true);
  setRadioReady(connection?.radioReady === true);
  setControlConnected(connection?.controlConnected === true);
  setRadioHealth(null);
}

/** Mounts the REAL `RadioLayout` behind a reactive `skinId`, with a resolved
 *  `SurfacePlan` in context so `zoneOwning()` can answer for real — same
 *  shape as `semantic-cw-keyer-wiring.component.test.ts`'s `renderHosted`. */
function renderHosted(
  skinId: 'desktop-v2' | 'sdr-test' = 'desktop-v2', provided: [unknown, unknown][] = [],
) {
  target = document.createElement('div');
  document.body.appendChild(target);
  const props = proxy({ skinId });
  const context = new Map<unknown, unknown>([[SURFACE_PLAN_CONTEXT_KEY, () =>
    resolveSurfacePlan(props.skinId === 'desktop-v2' ? desktopV2Layout : sdrTestLayout,
      readWorkspace({ version: 1 }).workspace)], ...provided]);
  component = mount(HostedRadioLayoutFixture, { target, props, context });
  flushSync();
  return props;
}

const q = <T extends HTMLElement>(sel: string) => target.querySelector(sel) as T | null;
const qAll = (sel: string) => target.querySelectorAll(sel);
const commands = () => vi.mocked(sendCommand).mock.calls.map(([name, params]) => ({ name, params }));
const press = (node: HTMLElement) => node.dispatchEvent(new MouseEvent('click', { bubbles: true }));

async function settleList(): Promise<void> {
  for (let turn = 0; turn < 50; turn++) { await Promise.resolve(); flushSync(); }
}

/**
 * MOR-6204: `vi.waitFor` polls on a 1 s wall clock, which the full suite
 * under load starves while the book's reply is still a few microtasks away
 * (the MOR-5212 pattern) — the poll's clock runs out, never the read. Drive
 * the microtask queue instead: every turn settles the pending promises and
 * flushes the render, so the wait ends when `check` holds, not when a
 * wall-clock budget does. The turn bound only keeps a broken read from
 * hanging the file; a passing run never waits on it.
 */
async function untilSettled(check: () => boolean, what: string): Promise<void> {
  for (let turn = 0; turn < 1_000; turn++) {
    await Promise.resolve();
    flushSync();
    if (check()) return;
  }
  expect(check(), `${what} (1_000 microtask turns)`).toBe(true);
}

/** MOR-4220: the list lives in a dialog the zone's Memory button opens. */
function openMemory(): HTMLElement {
  const button = q<HTMLButtonElement>('[data-testid="memory-open"]');
  expect(button, 'the Memory button').not.toBeNull();
  press(button!);
  flushSync();
  const dialog = q<HTMLElement>('[role="dialog"]');
  expect(dialog, 'the memory dialog').not.toBeNull();
  return dialog!;
}

beforeEach(() => {
  closeMemoryWindow();
  txHarness = new ManagedAppTxHarness();
  h.txController = txHarness.controller;
  h.session = { state: 'connected', epoch: 1 };
  h.sessionSubscriber = undefined;
  vi.mocked(sendCommand).mockClear();
  localStorage.clear();
});

afterEach(() => {
  if (component) unmount(component);
  component = null;
  vi.unstubAllGlobals();
  document.body.innerHTML = '';
  localStorage.clear();
  expect(h.sessionSubscriber).toBeUndefined();
  expect(h.authoritySubscribers.size).toBe(0);
});

/* ── (a) MOUNTING — desktop-v2 zone, zero legacy twins ─────────── */

describe('the memory button mounts on the declared desktop-v2 zone', () => {
  it('renders exactly one Memory button inside the memory zone, the window in its dialog, and zero sidebar panels', () => {
    useState(liveState(), liveCaps());
    renderHosted();
    const host = q('[data-zone-id="memory"]');
    expect(host).not.toBeNull();
    expect(host!.querySelectorAll('[data-testid="memory-open"]')).toHaveLength(1);
    // The opener is the shared button with the translated label (MOR-6204),
    // never a bare grey button.
    const button = host!.querySelector<HTMLButtonElement>('[data-testid="memory-open"]')!;
    expect(button.classList.contains('ui-button')).toBe(true);
    expect(button.textContent?.trim()).toBe('Memory');
    // MOR-6204: the same padded seat both sidebar MEMORY panels use — the
    // opener is never glued to the panel heading or the left edge.
    expect(button.closest('.memory-open-panel'), 'the shared padded opener seat').not.toBeNull();
    // The window is not on the page until the button opens it.
    expect(qAll('[data-testid="memory-window"]')).toHaveLength(0);
    openMemory();
    expect(qAll('[data-testid="memory-window"]')).toHaveLength(1);
    expect(qAll('[data-panel-id="memory"]')).toHaveLength(0);
  });
});

/* ── (b) TUNE — the real absolute VFO/mode intents, per channel ── */

describe('tuning a catalogue channel sets the VFO through the real intents, per channel', () => {
  // `liveCaps()` publishes no `memory` section (a radio without the fact, or
  // an older server), so the window opens on the RigPlane place: a row tunes
  // the VFO straight to its frequency and mode.
  it.each([5, 9])('channel %d: tuning it sends set_freq + set_mode exactly once', (ch) => {
    useState(liveState(), liveCaps());
    persistMemoryChannels(new Map([[ch, { freq: 14_074_000, mode: 'USB', name: '' }]]));
    renderHosted();
    const dialog = openMemory();
    const row = dialog.querySelector(`[data-testid="mw-row-local/${ch}"]`);
    expect(row, `the catalogue row`).not.toBeNull();
    press(row!.querySelector('button')!);
    flushSync();
    expect(commands()).toEqual([
      { name: 'set_freq', params: { freq: 14_074_000, receiver: 0 } },
      { name: 'set_mode', params: { mode: 'USB', receiver: 0 } },
    ]);
  });
});

/* ── (g) RECALL — the frame the server recalls with (MOR-5724) ────── */

/** One Recall click of `tests/fixtures/memory-recall-click-wire.json`. */
type RecallModel = 'IC-7610' | 'IC-705' | 'FTX-1' | 'IC-9700';
interface RecallClick {
  id: string;
  model: RecallModel;
  panel: 'catalogue' | 'radio-list';
  channel: number;
  group: number;
  request: { name: string; params: Record<string, unknown> };
  wire: string[];
}
const recallClicks = (recallClickWire as unknown as { clicks: RecallClick[] }).clicks;

/** The profile `[memory]` section the server serves for `model`: the
 *  state-wire goldens, which `tests/test_memory_capability.py` keeps equal
 *  to `/api/v1/capabilities`. The page gates `recall` on its `recall` fact. */
function servedMemory(model: RecallModel): MemoryCapability | undefined {
  const golden = (goldens as unknown as Record<RecallModel, { capabilities: Record<string, unknown> }>)[model];
  return validateCapabilities(golden.capabilities).memory;
}

/** `liveCaps()` as `model` serves its memory section, plus `extra` capability tags. */
function recallCaps(model: RecallModel, extra: string[] = []): Capabilities {
  const memory = servedMemory(model);
  return {
    ...liveCaps(), model, capabilities: ['dual_rx', ...extra],
    ...(memory === undefined ? {} : { memory }),
  };
}

/** `/api/v1/memories` answering with the one channel `click` recalls. */
function stubMemories(click: RecallClick): void {
  const memory = servedMemory(click.model)!;
  const page: MemoryPageDto = {
    addressing: memory.addressing, group: click.group,
    groups: { first: memory.firstGroup, last: memory.lastGroup },
    channels: { first: memory.firstChannel, last: memory.lastChannel }, recall: memory.recall,
    entries: [{
      group: click.group, channel: click.channel, empty: false, name: 'TEST RPT',
      frequencyHz: 146_940_000, mode: 'FM',
    }],
  };
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => page } as Response)));
}

describe('Recall sends the frame the server recalls with (MOR-5724)', () => {
  // Each row is one Recall click on one radio's own list. The page must send
  // exactly `request`: `tests/test_memory_recall.py` sends that same request
  // through the real WebServer and gets `wire` on the radio's wire, so a
  // `{channel}`-only frame here is a recall the radio never receives. The
  // catalogue clicks have no UI in this release (Recall from a radio row
  // only), so only the radio-list clicks run here.
  it.each(recallClicks.filter((click) => click.panel === 'radio-list'))(
    '$id: the Recall click sends the recall, and nothing else',
    async (click) => {
      stubMemories(click);
      useState(liveState(), recallCaps(click.model, ['memory_read']));
      renderHosted();
      const dialog = openMemory();
      const testid = `mw-row-radio/${click.group}/${click.channel}`;
      await untilSettled(
        () => dialog.querySelector(`[data-testid="${testid}"]`) !== null,
        `${click.id}: the radio row`,
      );
      const recall = dialog.querySelector(`[data-testid="${testid}"] button`);
      expect(recall, `${click.id}: the Recall button`).not.toBeNull();
      expect((recall as HTMLButtonElement).disabled).toBe(false);
      press(recall as HTMLElement);
      flushSync();
      expect(commands(), click.id).toEqual([click.request]);
    },
  );
});

it('makes no memories requests in a hosted layout without a memory zone, even with memory_read', async () => {
  const fetchMock = vi.fn().mockRejectedValue(new Error('Unexpected memories request'));
  vi.stubGlobal('fetch', fetchMock);
  useState(liveState(), { ...liveCaps(), capabilities: ['memory_read'] });

  renderHosted('sdr-test');
  await settleList();

  expect(q('[data-zone-id="memory"]')).toBeNull();
  expect(q('[data-testid="memory-window"]')).toBeNull();
  expect(fetchMock).not.toHaveBeenCalled();
});

it('fetches nothing until the window opens, refetches on reopen, and cancels the in-flight page on unmount', async () => {
  const signals: (AbortSignal | null | undefined)[] = [];
  const replies: ((response: Response) => void)[] = [];
  const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
    signals.push(init?.signal);
    return new Promise<Response>((resolve) => replies.push(resolve));
  });
  vi.stubGlobal('fetch', fetchMock);
  useState(liveState(), { ...liveCaps(), capabilities: ['memory_read'] });

  renderHosted();
  await settleList();
  // Mounted but closed: the book does not read.
  expect(fetchMock).toHaveBeenCalledTimes(0);

  openMemory();
  await untilSettled(() => fetchMock.mock.calls.length === 1, 'the first page request');
  expect(signals[0]?.aborted).toBe(false);
  expect(q('[data-testid="mw-reading"]') ?? q('[data-testid="mw-progress"]')).not.toBeNull();

  // Closing stops the read without another request; reopening reads again.
  press(q<HTMLElement>('[data-testid="mw-close"]')!);
  flushSync();
  await settleList();
  expect(fetchMock).toHaveBeenCalledTimes(1);
  openMemory();
  await untilSettled(() => fetchMock.mock.calls.length === 2, 'the reopen refetch');

  // Unmounting mid-flight aborts the page; its late reply reads nothing.
  await unmount(component!);
  component = null;
  expect(signals[1]?.aborted).toBe(true);
  replies[1]({ ok: true, status: 200, json: async () => ic705MemoryPage } as Response);
  await settleList();
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it('closing the host closes the window: a remount starts closed and reads nothing', async () => {
  // MOR-6204: the open state is module-shared, so destroying the host with
  // the window open must close it — the next mount must not show it open
  // and read the radio at once.
  const fetchMock = vi.fn().mockRejectedValue(new Error('Unexpected memories request'));
  vi.stubGlobal('fetch', fetchMock);
  useState(liveState(), { ...liveCaps(), capabilities: ['memory_read'] });

  renderHosted();
  await settleList();
  openMemory();
  expect(q('[data-testid="memory-window"]')).not.toBeNull();

  await unmount(component!);
  component = null;
  // The first mount's read is expected; the remount must not add one.
  expect(fetchMock).toHaveBeenCalledTimes(1);
  fetchMock.mockClear();

  renderHosted();
  await settleList();
  expect(q('[data-testid="memory-window"]')).toBeNull();
  expect(fetchMock).not.toHaveBeenCalled();
});

it('acquires IC-705 radio memories only with memory_read, renders them, and recalls a channel', async () => {
  // A small two-group book out of the golden page: group 0 carries the
  // golden's stored TEST RPT channel, group 1 is empty. The window reads
  // the whole book itself — no group chooser, no Reload, no More.
  const golden = ic705MemoryPage as MemoryPageDto;
  const requests: URL[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://localhost');
    expect(url.pathname).toBe('/api/v1/memories');
    requests.push(url);
    const group = Number(url.searchParams.get('group') ?? 0);
    // The server serializes EVERY slot of the range — an empty group is a
    // page of `empty: true` slots, never a page with no entries (MOR-6204).
    const entries = group === 0
      ? golden.entries.filter((entry) => entry.channel <= 4).map((entry) => ({ ...entry, group }))
      : [0, 1, 2, 3, 4].map((channel) => ({ group, channel, empty: true, status: 'empty' as const }));
    const page: MemoryPageDto = {
      ...golden, group, groups: { first: 0, last: 1 },
      channels: { first: 0, last: 4 }, entries,
    };
    return { ok: true, status: 200, json: async () => page } as Response;
  });
  vi.stubGlobal('fetch', fetchMock);
  const caps: Capabilities = {
    ...liveCaps(), model: 'IC-705', receivers: 1, vfoScheme: 'ab', capabilities: [],
  };

  useState(liveState(), caps);
  renderHosted();
  await settleList();
  expect(fetchMock).not.toHaveBeenCalled();
  const dialog = openMemory();
  // Without memory_read (and without a `memory` section here) the radio has
  // no features the window can show: the RigPlane place, no radio place.
  expect(dialog.querySelector('[data-testid="mw-place-radio"]')).toBeNull();
  expect(fetchMock).not.toHaveBeenCalled();
  await unmount(component!);
  component = null;
  target.remove();

  useState(liveState(), { ...caps, capabilities: ['memory_read'] });
  renderHosted();
  await settleList();
  // Mounted but closed: the book does not read.
  expect(fetchMock).not.toHaveBeenCalled();
  const dialog2 = openMemory();
  await untilSettled(() => requests.length > 0, 'the first page request');
  expect(Object.fromEntries(requests[0].searchParams)).toEqual({ count: '25' });
  // The whole small book reads itself: group 0, then the empty group 1.
  await untilSettled(() => requests.length === 2, 'the empty group 1 page');
  expect(requests.map((url) => Object.fromEntries(url.searchParams))).toEqual([
    { count: '25' },
    { group: '1', count: '25' },
  ]);
  const testid = 'mw-row-radio/0/4';
  await untilSettled(() => dialog2.querySelector(`[data-testid="${testid}"]`) !== null, 'the TEST RPT row');
  const row = dialog2.querySelector(`[data-testid="${testid}"]`);
  expect(row?.textContent).toContain('TEST RPT');
  expect(row?.textContent).toContain('146.940 000');
  expect(row?.textContent).toContain('FM');
  expect(commands()).toEqual([]);

  const recall = row!.querySelector('button');
  expect(recall, 'the Recall button').not.toBeNull();
  expect((recall as HTMLButtonElement).disabled).toBe(false);
  press(recall as HTMLElement);
  flushSync();
  // These caps publish no `memory` section, so the recall keeps the older
  // select shape (MOR-5724 keeps the `recall` frames for the cases above).
  expect(commands()).toEqual([{ name: 'set_memory_mode', params: { channel: 4, group: 0 } }]);
});

/* ── (d) MOUNT LIFECYCLE across a layout that declares no memory zone ── */

describe('the button unmounts on a layout that declares no memory zone, and remounts once', () => {
  // `sdrTestLayout` declares no `memory` zone (only `desktop-v2` does), so
  // `declared.has('memory')` is false there and the MOR-1364 suppression
  // channel's own rule applies: the sidebar opener is NOT suppressed on a
  // layout that never declared the zone (the same rule every other
  // MOR-1364 family follows — e.g. `cwKeyer`'s legacy panel reappears on an
  // undeclaring layout too). The sidebar opener showing here is therefore
  // the CORRECT behaviour, not a residual double-presentation.
  it('desktop-v2 -> sdr-test -> desktop-v2', () => {
    useState(liveState(), liveCaps());
    const props = renderHosted();
    expect(qAll('[data-testid="memory-open"]')).toHaveLength(1);
    expect(qAll('[data-panel-id="memory"]')).toHaveLength(0);

    props.skinId = 'sdr-test';
    flushSync();
    expect(qAll('[data-testid="memory-open"]')).toHaveLength(1);
    expect(qAll('[data-panel-id="memory"]')).toHaveLength(1);

    props.skinId = 'desktop-v2';
    flushSync();
    expect(qAll('[data-testid="memory-open"]')).toHaveLength(1);
    expect(qAll('[data-panel-id="memory"]')).toHaveLength(0);
  });
});

/* ── MOR-7061: no Memory surface on a receive-only radio ── */

describe('no Memory surface on a receive-only radio', () => {
  it('mounts no opener and keeps no empty zone frame', () => {
    useState(liveState(), { ...liveCaps(), receiveOnly: true });
    renderHosted();
    // The declared-zone surface stays unmounted (a stored channel exists
    // to be tuned to, which Core refuses), and the sidebars' own MEMORY
    // panels are gated the same way — no opener anywhere, no empty frame.
    expect(qAll('[data-testid="memory-open"]')).toHaveLength(0);
    expect(q('.surface-zone[data-zone-id="memory"]')).toBeNull();
    expect(qAll('[data-panel-id="memory"]')).toHaveLength(0);
  });
});

/* ── (f) MOR-4220: the memory list opens in a dialog ────────────── */

describe('the Memory button opens the window in the shared dialog', () => {
  it('opens on click, moves focus inside, and Escape closes it and returns focus to the button', async () => {
    useState(liveState(), liveCaps());
    renderHosted();
    const button = q<HTMLButtonElement>('[data-testid="memory-open"]')!;
    expect(button.getAttribute('aria-haspopup')).toBe('dialog');
    expect(button.getAttribute('aria-expanded')).toBe('false');
    expect(button.textContent?.trim()).toBe('Memory');
    button.focus();
    const dialog = openMemory();
    await Promise.resolve();
    expect(button.getAttribute('aria-expanded')).toBe('true');
    expect(dialog.getAttribute('aria-modal')).toBe('true');
    expect(dialog.querySelector('h1')?.textContent).toBe('Memory');
    expect(dialog.querySelectorAll('h1, h2')).toHaveLength(1);
    expect(dialog.contains(document.activeElement)).toBe(true);

    (document.activeElement as HTMLElement).dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    flushSync();
    await Promise.resolve();
    expect(q('[role="dialog"]')).toBeNull();
    expect(qAll('[data-testid="memory-window"]')).toHaveLength(0);
    expect(button.getAttribute('aria-expanded')).toBe('false');
    expect(document.activeElement).toBe(button);
  });

  it('closes on a backdrop click and on its close button, never on a click inside', () => {
    useState(liveState(), liveCaps());
    renderHosted();
    const dialog = openMemory();
    press(dialog.querySelector<HTMLElement>('[data-testid="memory-window"]')!);
    flushSync();
    expect(q('[role="dialog"]')).not.toBeNull();
    press(q<HTMLElement>('[data-testid="frequency-entry-dialog-backdrop"]')!);
    flushSync();
    expect(q('[role="dialog"]')).toBeNull();

    openMemory();
    press(q<HTMLElement>('[role="dialog"] button[aria-label="Close"]')!);
    flushSync();
    expect(q('[role="dialog"]')).toBeNull();
  });

  it('keeps Tab inside the dialog', () => {
    useState(liveState(), liveCaps());
    persistMemoryChannels(new Map([[3, { freq: 7_074_000, mode: 'LSB', name: '' }]]));
    renderHosted();
    const dialog = openMemory();
    const focusables = [...dialog.querySelectorAll<HTMLElement>(
      'input:not([disabled]), button:not([disabled]), [tabindex]:not([tabindex="-1"])',
    )];
    expect(focusables.length).toBeGreaterThan(1);
    focusables[focusables.length - 1].focus();
    focusables[focusables.length - 1].dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }),
    );
    expect(document.activeElement).toBe(focusables[0]);
  });
});

it.each([
  { action: 'Store', opener: 'mw-store', pending: 'mw-store-channel' },
  { action: 'Clear', opener: 'mw-clear-open', pending: 'mw-clear-ask' },
])('closes an open $action dialog when the provider generation changes', ({ opener, pending }) => {
  const caps: Capabilities = {
    ...liveCaps(), capabilities: ['dual_rx', 'memory_write', 'memory_clear'],
  };
  // The capabilities store keeps the newest provider generation between
  // cases, so each case starts from it and state and capabilities agree.
  const generation = Number(getCapabilities()?.providerGeneration ?? 0);
  useState(
    { ...liveState(), providerGeneration: generation },
    { ...caps, providerGeneration: generation },
  );
  renderHosted();
  const dialog = openMemory();
  const button = dialog.querySelector<HTMLButtonElement>(`[data-testid="${opener}"]`);
  expect(button?.disabled).toBe(false);
  press(button!);
  flushSync();

  const pendingDialog = () => q(`[data-testid="${pending}"]`);
  expect(pendingDialog()).not.toBeNull();

  // Keep the radio model, layout and control session fixed.
  useState(
    { ...liveState(), providerGeneration: generation + 1 },
    { ...caps, providerGeneration: generation + 1 },
  );
  flushSync();

  expect(pendingDialog()).toBeNull();
  expect(dialog.contains(q('[data-testid="memory-window"]'))).toBe(true);
  expect(button?.getAttribute('aria-expanded')).toBe('false');
  expect(commands()).toEqual([]);
});

it('a reconnect to another radio of the same layout starts a fresh read; rows of the lost connection are view-only (MOR-6204)', async () => {
  // The read book is keyed to ONE authority — the provider generation and
  // the control-session epoch. Reconnecting to another radio of the same
  // model and memory layout must not serve the old rows to the new
  // connection, and a recall must never hit a station the kept list no
  // longer describes.
  const page: MemoryPageDto = {
    addressing: 'group_channel', group: 0,
    groups: { first: 0, last: 0 }, channels: { first: 0, last: 0 }, recall: true,
    entries: [{ group: 0, channel: 0, empty: false, name: 'TEST RPT', frequencyHz: 146_940_000, mode: 'FM' }],
  };
  const fetchMock = vi.fn(async () => ({ ok: true, status: 200, json: async () => page } as Response));
  vi.stubGlobal('fetch', fetchMock);
  const caps: Capabilities = {
    ...liveCaps(), model: 'IC-705', receivers: 1, vfoScheme: 'ab', capabilities: ['memory_read'],
  };
  useState(liveState(), caps);
  renderHosted();
  const dialog = openMemory();
  const testid = 'mw-row-radio/0/0';
  await untilSettled(() => dialog.querySelector(`[data-testid="${testid}"]`) !== null, 'the stored row');
  const recallOf = () => dialog.querySelector<HTMLButtonElement>(`[data-testid="${testid}"] button`);
  expect(recallOf()?.disabled).toBe(false);

  // The control session drops: the kept rows stay visible but turn
  // view-only — recall is impossible while the list describes a radio that
  // may no longer be on the wire.
  h.session = { state: 'disconnected', epoch: 1 };
  h.sessionSubscriber?.(h.session);
  flushSync();
  expect(recallOf()?.disabled).toBe(true);

  // A new authority — same model and memory layout, new provider generation
  // and session epoch — drops the book at once and reads again.
  const requestsBefore = fetchMock.mock.calls.length;
  useState(
    { ...liveState(), providerGeneration: 1 } as ServerState,
    { ...caps, providerGeneration: 1 },
  );
  h.session = { state: 'connected', epoch: 2 };
  h.sessionSubscriber?.(h.session);
  flushSync();
  // The old rows are gone at once, not served to the new connection…
  expect(dialog.querySelector(`[data-testid="${testid}"]`)).toBeNull();
  // …and the fresh read brings the new authority's rows, recallable again.
  await untilSettled(() => dialog.querySelector(`[data-testid="${testid}"]`) !== null, 'the fresh read');
  expect(fetchMock.mock.calls.length).toBeGreaterThan(requestsBefore);
  expect(recallOf()?.disabled).toBe(false);
});

it('a radio drop turns the place view-only with the notice and sends nothing; return goes live again (MOR-6203)', async () => {
  // The defect: browser-to-server link up, radio unplugged
  // (`rigConnected=false`, `radioReady=false`) — the window stayed live,
  // Store answered the raw "radio health is degraded". The place must follow
  // the SAME shared rule the transport refuses commands with.
  const page: MemoryPageDto = {
    addressing: 'group_channel', group: 0,
    groups: { first: 0, last: 0 }, channels: { first: 0, last: 0 }, recall: true,
    entries: [{ group: 0, channel: 0, empty: false, name: 'TEST RPT', frequencyHz: 146_940_000, mode: 'FM' }],
  };
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => page } as Response)));
  const caps: Capabilities = {
    ...liveCaps(), model: 'IC-705', receivers: 1, vfoScheme: 'ab',
    capabilities: ['memory_read', 'memory_write', 'memory_clear'],
  };
  // The capabilities store keeps the newest provider generation between
  // cases: state and capabilities must agree or every write is blocked.
  const generation = Number(getCapabilities()?.providerGeneration ?? 0);
  useState(
    { ...liveState(), providerGeneration: generation },
    { ...caps, providerGeneration: generation },
  );
  renderHosted();
  const dialog = openMemory();
  const testid = 'mw-row-radio/0/0';
  await untilSettled(() => dialog.querySelector(`[data-testid="${testid}"]`) !== null, 'the stored row');
  const recallOf = () => dialog.querySelector<HTMLButtonElement>(`[data-testid="${testid}"] button`);
  const storeButtonOf = () => dialog.querySelector<HTMLButtonElement>('[data-testid="mw-store"]');
  expect(recallOf()?.disabled).toBe(false);
  expect(dialog.querySelector('[data-testid="mw-lost"]')).toBeNull();
  expect(storeButtonOf()?.getAttribute('aria-disabled')).toBeNull();

  // An already open Store dialog must not send once the radio drops.
  press(storeButtonOf()!);
  flushSync();
  expect(q('[data-testid="mw-store-channel"]')).not.toBeNull();
  const storeGoOf = () => q<HTMLButtonElement>('[data-testid="mw-store-go"]');

  // The radio is unplugged; the session stays connected.
  setRigConnected(false);
  setRadioReady(false);
  setControlConnected(false);
  setRadioHealth(null);
  flushSync();

  expect(dialog.querySelector('[data-testid="mw-lost"]')).not.toBeNull();
  expect(dialog.querySelector('[data-testid="mw-readonly"]')).not.toBeNull();
  expect(recallOf()?.disabled).toBe(true);
  expect(storeButtonOf()?.getAttribute('aria-disabled')).toBe('true');
  expect(storeButtonOf()?.title).toBeTruthy();
  expect(storeGoOf()?.getAttribute('aria-disabled')).toBe('true');
  vi.mocked(sendCommand).mockClear();
  press(recallOf()!);
  flushSync();
  press(storeGoOf()!);
  flushSync();
  expect(commands()).toEqual([]);

  // The radio is back on the same connection: the kept book goes live again.
  setRigConnected(true);
  setRadioReady(true);
  setControlConnected(true);
  setRadioHealth(null);
  flushSync();

  expect(dialog.querySelector('[data-testid="mw-lost"]')).toBeNull();
  expect(recallOf()?.disabled).toBe(false);
  expect(storeButtonOf()?.getAttribute('aria-disabled')).toBeNull();
  expect(dialog.querySelector(`[data-testid="${testid}"]`)).not.toBeNull();
  press(recallOf()!);
  flushSync();
  expect(commands().length).toBeGreaterThan(0);
});

it('a window opened while the radio is already unavailable shows the place with the notice (MOR-6203)', async () => {
  const page: MemoryPageDto = {
    addressing: 'group_channel', group: 0,
    groups: { first: 0, last: 0 }, channels: { first: 0, last: 0 }, recall: true,
    entries: [{ group: 0, channel: 0, empty: false, name: 'TEST RPT', frequencyHz: 146_940_000, mode: 'FM' }],
  };
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => page } as Response)));
  const caps: Capabilities = {
    ...liveCaps(), model: 'IC-705', receivers: 1, vfoScheme: 'ab', capabilities: ['memory_read'],
  };
  useState(liveState(), caps);
  setRigConnected(false);
  setRadioReady(false);
  setRadioHealth(null);
  renderHosted();
  const dialog = openMemory();
  // The radio place is there with the notice — not hidden, no crash.
  expect(dialog.querySelector('[data-testid="mw-place-radio"]')).not.toBeNull();
  expect(dialog.querySelector('[data-testid="mw-lost"]')).not.toBeNull();
  const testid = 'mw-row-radio/0/0';
  await untilSettled(() => dialog.querySelector(`[data-testid="${testid}"]`) !== null, 'the kept row');
  expect(dialog.querySelector<HTMLButtonElement>(`[data-testid="${testid}"] button`)?.disabled).toBe(true);
  vi.mocked(sendCommand).mockClear();
  press(dialog.querySelector(`[data-testid="${testid}"] button`) as HTMLElement);
  flushSync();
  expect(commands()).toEqual([]);
});

it('a radio change while unavailable drops the old rows but keeps the notice', async () => {
  // The defect: with the session connected but the radio unavailable, a
  // change of caps to another radio was ignored — the window kept the old
  // radio's name and rows. A changed radio must go through the normal path
  // with `live: false`, so the old book is reset and nothing of the old
  // radio stays, while the notice stays on.
  const page: MemoryPageDto = {
    addressing: 'group_channel', group: 0,
    groups: { first: 0, last: 0 }, channels: { first: 0, last: 0 }, recall: true,
    entries: [{ group: 0, channel: 0, empty: false, name: 'TEST RPT', frequencyHz: 146_940_000, mode: 'FM' }],
  };
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => page } as Response)));
  const caps: Capabilities = {
    ...liveCaps(), model: 'IC-705', receivers: 1, vfoScheme: 'ab', capabilities: ['memory_read'],
  };
  // The capabilities store keeps the newest provider generation between
  // cases: state and capabilities must agree or every write is blocked.
  const generation = Number(getCapabilities()?.providerGeneration ?? 0);
  useState(
    { ...liveState(), providerGeneration: generation },
    { ...caps, providerGeneration: generation },
  );
  renderHosted();
  const dialog = openMemory();
  const testid = 'mw-row-radio/0/0';
  await untilSettled(() => dialog.querySelector(`[data-testid="${testid}"]`) !== null, 'the stored row');
  const recallOf = () => dialog.querySelector<HTMLButtonElement>(`[data-testid="${testid}"] button`);
  expect(recallOf()?.disabled).toBe(false);

  // The radio drops while the session stays connected: the kept rows stay
  // visible but turn view-only.
  setRigConnected(false);
  setRadioReady(false);
  setControlConnected(false);
  setRadioHealth(null);
  flushSync();
  expect(dialog.querySelector('[data-testid="mw-lost"]')).not.toBeNull();
  expect(recallOf()?.disabled).toBe(true);

  // Caps and state move to another radio model with a newer provider
  // generation while the radio stays unavailable: the old row is gone at
  // once — the book is reset, not served to the new radio — and the notice
  // stays.
  const nextGeneration = Number(getCapabilities()?.providerGeneration ?? 0) + 1;
  useState(
    { ...liveState(), providerGeneration: nextGeneration } as ServerState,
    { ...caps, model: 'IC-7610', providerGeneration: nextGeneration },
  );
  setRigConnected(false);
  setRadioReady(false);
  setControlConnected(false);
  setRadioHealth(null);
  flushSync();
  expect(dialog.querySelector(`[data-testid="${testid}"]`)).toBeNull();
  expect(dialog.querySelector('[data-testid="mw-lost"]')).not.toBeNull();

  // The fresh read serves the new radio, still view-only while unavailable.
  await untilSettled(() => dialog.querySelector(`[data-testid="${testid}"]`) !== null, 'the new radio row');
  expect(dialog.querySelector('[data-testid="mw-lost"]')).not.toBeNull();
  expect(recallOf()?.disabled).toBe(true);
});

describe('MOR-6388 dual receivers without an A/B slot, through the page', () => {
  const noSlot = (unread: string[] = []): ServerState => {
    const state = liveState();
    const fields = state.fieldStatus as Record<string, unknown>;
    for (const path of Object.keys(fields)) if (/activeSlot|vfo[AB]/.test(path) || unread.includes(path)) fields[path] = { ...fresh, observed: false, freshness: 'unknown', availability: 'missing' };
    return { ...state, providerGeneration: Number(getCapabilities()?.providerGeneration ?? 0) } as ServerState;
  };
  const withGeneration = (caps: Capabilities) => ({ ...caps, providerGeneration: Number(getCapabilities()?.providerGeneration ?? 0) });
  it('IC-7610 number grid: a click recalls', () => {
    useState(noSlot(), withGeneration(recallCaps('IC-7610', ['memory_write', 'memory_clear'])));
    renderHosted(); const dialog = openMemory();
    press(dialog.querySelector<HTMLElement>('[data-testid="mw-slot-5"]')!); flushSync();
    expect(commands()).toEqual([{ name: 'set_memory_mode', params: { channel: 5, recall: true } }]);
    for (const id of ['mw-store', 'mw-clear-open']) expect(dialog.querySelector(`[data-testid="${id}"]`)!.getAttribute('aria-disabled')).toBeNull();
  });
  it.each([[[], null], [['active'], 'which receiver'], [['main.mode'], 'frequency and mode']] as const)('RigPlane row with %j unread', (unread, reason) => {
    useState(noSlot([...unread]), withGeneration(liveCaps()));
    persistMemoryChannels(new Map([[5, { freq: 14_074_000, mode: 'USB', name: '' }]]));
    renderHosted(); const dialog = openMemory();
    const row = dialog.querySelector<HTMLButtonElement>('[data-testid="mw-row-local/5"] button')!;
    if (reason !== null) expect(row.title).toContain(reason);
    expect(row.getAttribute('aria-disabled')).toBe(reason === null ? null : 'true');
    press(row); flushSync();
    expect(commands()).toHaveLength(reason === null ? 2 : 0);
  });
});

// The FTX-1 reports its memory mode; the Icom radios only acknowledge ours.
it.each([
  ['IC-705', { lastCommandedSource: 'memory', lastRecalledGroup: 12, lastRecalledChannel: 4 }, 'MEM 4'],
  ['IC-7300', { lastCommandedSource: 'memory', lastRecalledGroup: 0, lastRecalledChannel: 7 }, 'MEM 7'],
  ['FTX-1', { tuningSource: 'memory', memoryChannel: 25, memoryChannelName: 'Cape Coral' }, 'MEM 25 · Cape Coral'],
])('%s: the open window shows the channel and its button returns to the VFO (MOR-5861)', (model, tuning, text) => {
  useState({ ...liveState(), ...tuning } as ServerState, {
    ...liveCaps(), model, capabilities: ['dual_rx', 'select_tuning_source'],
  });
  renderHosted('desktop-v2', [[MEMORY_TAG_LEAVE_CONTEXT_KEY, memoryTagLeave]]);
  const dialog = openMemory();
  expect(dialog.querySelector('[data-testid="memory-return"] [data-memory-tag]')?.textContent).toBe(text);
  press(dialog.querySelector<HTMLElement>('[data-testid="memory-return-vfo"]')!);
  flushSync();
  expect(commands()).toEqual([{ name: 'set_memory_mode', params: { source: 'vfo' } }]);
});

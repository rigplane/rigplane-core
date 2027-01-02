/**
 * MOR-7262 — choosing VFO A or VFO B, composed: the real view-model adapter,
 * the real command handlers and the real surfaces; only the transport and
 * runtime seams are replaced.
 *
 * Isolated pool by name (`*.component.test.ts`), per the MOR-1272 doctrine.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';
import { t } from '$lib/i18n';
import { validateCapabilities, type Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';

interface Authority {
  state: unknown; caps: unknown;
  session: { state: 'connected' | 'disconnected'; epoch: number };
  rxAudioTarget: { muted: boolean; rxEnabled: boolean };
}
const h = vi.hoisted(() => ({
  state: null as unknown,
  caps: null as unknown,
  controlSession: { state: 'connected', epoch: 1 } as Authority['session'],
  subscribers: new Set<(next: Authority) => void>(),
  sessionSubscribers: new Set<(next: Authority['session']) => void>(),
  txController: null as ManagedAppTxController | null,
}));

vi.mock('$lib/transport/ws-client', () => ({ sendCommand: vi.fn() }));
vi.mock('$lib/runtime/commands/radio-intents', async () => {
  const { sendCommand } = await import('$lib/transport/ws-client');
  return {
    dispatchRadioIntent: ({ name, params }: { name: string; params: Record<string, unknown> }) => {
      sendCommand(name, params);
      return { id: `test-${name}`, name, params, originalEpoch: h.controlSession.epoch, status: 'pending' };
    },
    currentControlSessionEpoch: () => h.controlSession.epoch,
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
  hasCapability: vi.fn((tag: string) => (h.caps as Capabilities | null)?.capabilities.includes(tag) ?? false),
  getControlRange: vi.fn(() => null),
  getKeyboardConfig: vi.fn(() => null),
  getSmeterCalibration: vi.fn(() => null),
  getSmeterRedline: vi.fn(() => null),
  getScopeSource: vi.fn(() => null),
}));
vi.mock('$lib/audio/audio-manager', () => ({
  audioManager: {
    get rxEnabled() { return true; },
    startRx: vi.fn(), stopRx: vi.fn(), setRxVolume: vi.fn(), setAudioConfig: vi.fn(),
  },
}));
vi.mock('$lib/runtime/frontend-runtime', () => ({
  runtime: {
    onTxAudioDied: () => () => {},
    get state() { return h.state; },
    get caps() { return h.caps; },
    get controlSession() { return h.controlSession; },
    subscribeControlSession(handler: (next: Authority['session']) => void) {
      h.sessionSubscribers.add(handler);
      return () => { h.sessionSubscribers.delete(handler); };
    },
    subscribeControlAuthority(handler: (next: Authority) => void) {
      h.subscribers.add(handler);
      handler({
        state: h.state, caps: h.caps, session: h.controlSession,
        rxAudioTarget: Object.freeze({ muted: false, rxEnabled: true }),
      });
      return () => { h.subscribers.delete(handler); };
    },
    audio: { muted: false, rxEnabled: true, volume: 42 },
    connectionAudio: true,
    get rxEnabled() { return true; },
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
  getManagedAppTxController: () => h.txController,
}));
vi.mock('$lib/runtime/adapters/mod-input-tx-guard.svelte', () => ({
  deriveModInputTxGuardProps: () => ({ visible: false, sourceLabel: 'MIC' }),
  getModInputTxGuardHandlers: () => ({ onSetLan: vi.fn(), onDismiss: vi.fn() }),
}));

import { sendCommand } from '$lib/transport/ws-client';
import goldenFile from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';
import { makeVfoHandlers } from '$lib/runtime/commands/panel-commands';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import SemanticRadioSurfaces from '../SemanticRadioSurfaces.svelte';
import HostedRadioLayoutFixture from '../../layout/__tests__/fixtures/HostedRadioLayoutFixture.svelte';

/** Documents of the real server, one entry per shipped profile. */
const goldens = goldenFile as unknown as Record<string, {
  capabilities: unknown; allObserved?: { data: ServerState };
}>;
const MODELS = Object.keys(goldens).sort();
const capabilitiesOf = (model: string) =>
  validateCapabilities(structuredClone(goldens[model].capabilities));
/** Three profiles have no fully observed state document: they borrow another radio's. */
const SIBLING: Record<string, string> = { 'IC-7300MK2': 'IC-7300', X6100: 'X6200', 'TX-500': 'FT-991A' };
const stateOf = (model: string) => structuredClone(goldens[SIBLING[model] ?? model].allObserved!.data);

/** FT-991A can only exchange its two VFOs; the rest have one per receiver. */
const WITHOUT_KEYS = ['FT-991A', 'FTX-1', 'IC-7110', 'IC-7610', 'IC-9700'];

const KEYS = '[data-standard-select-vfo], [data-vfo-select-absolute]';

/** What a document of the same radio without `vfoSelect` (an older server) says. */
function older(caps: Capabilities): Capabilities {
  const { vfoSelect: _vfoSelect, ...rest } = caps;
  return rest as Capabilities;
}

const fresh = {
  storePath: 'x', observed: true, freshness: 'fresh', availability: 'available',
  lastObservedMonotonic: 1,
};
/** When the letter was last read: later in every document `pairState` makes. */
let letterReadAt = 1;
/** A radio with two named VFOs; `activeSlot` null: it does not say which is in use. */
function pairState(activeSlot: 'A' | 'B' | null, over: Partial<ServerState> = {}): ServerState {
  const slot = (freqHz: number) => ({ freqHz, mode: 'USB', filterNum: 1, dataMode: 0 });
  const paths = ['active', 'split', 'txTarget', 'main.freqHz', 'main.mode', 'main.filter',
    ...(activeSlot === null ? [] : ['main.activeSlot']),
    ...['vfoA', 'vfoB'].flatMap((id) => ['freqHz', 'mode', 'filterNum'].map((leaf) => `main.${id}.${leaf}`))];
  return {
    stateContractVersion: 1, providerGeneration: 1, active: 'MAIN', split: false, ptt: false,
    txTarget: { status: 'known', receiver: 'MAIN', slot: 'A', frequencyHz: 14_250_000 },
    main: { ...slot(14_250_000), filter: 1, activeSlot, vfoA: slot(14_250_000), vfoB: slot(7_100_000) },
    ...over,
    fieldStatus: Object.fromEntries(paths.map((path) => [path, path === 'main.activeSlot'
      ? { ...fresh, lastObservedMonotonic: letterReadAt++ } : fresh])),
  } as unknown as ServerState;
}
const pairCaps = (over: Partial<Capabilities> = {}): Capabilities => ({
  stateContractVersion: 1, providerGeneration: 1, model: 'unfamiliar radio',
  scope: false, audio: true, tx: true,
  capabilities: ['audio', 'tx', 'split'], receivers: 1, vfoScheme: 'ab', vfoReadback: 'absolute',
  freqRanges: [], modes: [], filters: [], txBands: null, scopeSource: null, audioFftAvailable: false,
  audioConfig: { sampleRate: 48000, channels: 1, codecs: ['pcm16'] },
  webrtc: { available: false, enabled: false },
  ...over,
} as unknown as Capabilities);

let target: HTMLDivElement;
let component: ReturnType<typeof mount> | null = null;

function render(vfoAppearance: 'semantic' | 'sdr' | 'standard' = 'standard'): HTMLElement {
  target = document.createElement('div');
  document.body.appendChild(target);
  component = mount(SemanticRadioSurfaces, { target, props: { vfoAppearance } });
  flushSync();
  return target;
}
const keysIn = (root: ParentNode) => [...root.querySelectorAll<HTMLButtonElement>(KEYS)];
const commands = () => vi.mocked(sendCommand).mock.calls;

beforeEach(() => {
  h.txController = new ManagedAppTxHarness().controller;
  h.controlSession = { state: 'connected', epoch: 1 };
  h.subscribers.clear();
  h.sessionSubscribers.clear();
  h.state = pairState('A');
  h.caps = pairCaps();
  vi.mocked(sendCommand).mockClear();
});
afterEach(() => {
  if (component) unmount(component);
  component = null;
  target?.remove();
  vi.useRealTimers();
});

describe('the server says whether VFO A or B can be chosen', () => {
  it('covers every shipped profile', () => { expect(MODELS).toHaveLength(13); });

  it.each(MODELS)('%s: Standard draws the two keys only where a selection works', (model) => {
    h.caps = capabilitiesOf(model);
    h.state = stateOf(model);
    const letters = keysIn(render()).map((key) => key.textContent?.trim());
    expect(letters).toEqual(WITHOUT_KEYS.includes(model) ? [] : ['A', 'B']);
    expect(sendCommand).not.toHaveBeenCalled();
  });

  it.each([
    ['ab, an older server', {}, true],
    ['ab, selectable', { vfoSelect: true }, true],
    ['ab, not selectable', { vfoSelect: false }, false],
    ['one readout, an older server with the vfo tag', { vfoScheme: 'single', capabilities: ['vfo'] }, true],
    ['one readout, an older server without it', { vfoScheme: 'single' }, false],
    ['one readout, selectable', { vfoScheme: 'single', vfoSelect: true }, true],
    ['one readout, not selectable', { vfoScheme: 'single', capabilities: ['vfo'], vfoSelect: false }, false],
  ] as const)('%s: keys and command agree', (_name, over, offered) => {
    h.caps = pairCaps(over as unknown as Partial<Capabilities>);
    for (const appearance of ['standard', 'sdr', 'semantic'] as const) {
      const root = render(appearance);
      const buttons = [...root.querySelectorAll<HTMLButtonElement>(`${KEYS}, [data-vfo-select]`)];
      expect(buttons.length > 0, appearance).toBe(offered);
      buttons.find((button) => /B$/.test(button.textContent?.trim() ?? ''))?.click();
      flushSync();
      expect(commands(), appearance).toEqual(offered ? [['set_vfo', { vfo: 'B' }]] : []);
      vi.mocked(sendCommand).mockClear();
      unmount(component!);
      component = null;
      root.remove();
    }
    makeVfoHandlers().onVfoSelect('MAIN', 'B');
    expect(commands()).toEqual(offered ? [['set_vfo', { vfo: 'B' }]] : []);
  });

  it('leaves the choice of a receiver alone', () => {
    // The stored document is of a server without a connected radio: no tags.
    h.caps = { ...capabilitiesOf('FTX-1'), capabilities: ['dual_rx'] };
    expect((h.caps as Capabilities).vfoSelect).toBe(false);
    h.state = stateOf('FTX-1');
    render('semantic').querySelector<HTMLButtonElement>('[data-vfo-tile][data-vfo-receiver="SUB"] [data-vfo-select]')!.click();
    expect(commands()).toEqual([['set_vfo', { vfo: 'SUB' }]]);
  });

  it('accepts only a boolean, and a document without the value', () => {
    const body = goldens['IC-7300'].capabilities as Record<string, unknown>;
    expect(validateCapabilities({ ...body, vfoSelect: false }).vfoSelect).toBe(false);
    expect(validateCapabilities(older(body as unknown as Capabilities))).not.toHaveProperty('vfoSelect');
    for (const vfoSelect of ['true', 1, null]) {
      expect(() => validateCapabilities({ ...body, vfoSelect })).toThrow(/vfoSelect/);
    }
  });
});

describe('the A and B keys can be placed in any hosted layout', () => {
  const key = (place: string, letter: 'A' | 'B') =>
    target.querySelector<HTMLButtonElement>(`[data-vfo-place="${place}"] [data-standard-select-vfo="${letter}"]`)!;
  const standardKey = (letter: 'A' | 'B') =>
    target.querySelector<HTMLButtonElement>(`[data-instrument-bridge] [data-standard-select-vfo="${letter}"]`)!;
  const everyKey = (letter: 'A' | 'B') => [key('first', letter), key('second', letter), standardKey(letter)];
  const lit = (root: ParentNode = target) => keysIn(root)
    .filter((node) => node.dataset.active === 'true').map((node) => node.textContent?.trim());
  const press = (node: HTMLButtonElement) => { node.click(); flushSync(); };

  function place(vfoPlaces: string[] = ['first', 'second']): { vfoPlaces: string[] } {
    target = document.createElement('div');
    document.body.appendChild(target);
    const props = proxy({ vfoPlaces }) as { vfoPlaces: string[] };
    component = mount(HostedRadioLayoutFixture, { target, props });
    flushSync();
    return props;
  }
  function publish(): void {
    for (const handler of h.sessionSubscribers) handler(h.controlSession);
    for (const handler of h.subscribers) {
      handler({
        state: h.state, caps: h.caps, session: h.controlSession,
        rxAudioTarget: Object.freeze({ muted: false, rxEnabled: true }),
      });
    }
    flushSync();
  }

  it.each(MODELS)('%s: a layout gets the keys only for a pair that can be chosen from', (model) => {
    h.caps = capabilitiesOf(model);
    h.state = stateOf(model);
    place(['only']);
    const expected = WITHOUT_KEYS.includes(model) ? [] : ['A', 'B'];
    expect(keysIn(target.querySelector('[data-vfo-place="only"]')!).map((node) => node.textContent?.trim()))
      .toEqual(expected);
    expect(sendCommand).not.toHaveBeenCalled();
  });

  it('one press in one of three copies sends one command, and every copy waits for the radio', () => {
    place();
    expect(lit()).toEqual(['A', 'A', 'A']);
    press(key('second', 'B'));
    for (const node of everyKey('B')) {
      expect(node.disabled).toBe(true);
      expect(node.title).toBe(t('core.vfo.select.pendingReason'));
      press(node);
    }
    // Only the VFO is chosen: no receiver, split or transmit command.
    expect(commands()).toEqual([['set_vfo', { vfo: 'B' }]]);
    // The old letter stays lit until the radio names the new one.
    expect(lit()).toEqual(['A', 'A', 'A']);

    h.state = pairState('B');
    publish();
    expect(lit()).toEqual(['B', 'B', 'B']);
    expect(everyKey('A').map((node) => node.disabled)).toEqual([false, false, false]);
    press(standardKey('A'));
    expect(commands()).toEqual([['set_vfo', { vfo: 'B' }], ['set_vfo', { vfo: 'A' }]]);
  });

  it('a press in the Standard header waits with the placed keys too', () => {
    place();
    const header = target.querySelector<HTMLButtonElement>('[data-standard-vfo-slot="B"] .panel-header')!;
    press(header);
    press(header);
    press(key('first', 'B'));
    expect(commands()).toEqual([['set_vfo', { vfo: 'B' }]]);
  });

  it('marks no letter while the radio has not named one, and both keys work', () => {
    vi.useFakeTimers();
    h.state = pairState(null);
    place();
    expect(lit()).toEqual([]);
    for (const letter of ['A', 'B'] as const) {
      expect(everyKey(letter).map((node) => node.disabled)).toEqual([false, false, false]);
      press(key('first', letter));
      press(key('second', letter === 'A' ? 'B' : 'A'));
      expect(commands()).toEqual([['set_vfo', { vfo: letter }]]);
      expect(lit()).toEqual([]);
      vi.mocked(sendCommand).mockClear();
      vi.advanceTimersByTime(2499);
      flushSync();
      expect(key('second', letter).disabled).toBe(true);
      vi.advanceTimersByTime(1);
      flushSync();
    }
  });

  /** Rows that carry only a frequency beside the selected readout (MOR-5388):
   *  the acknowledged slot is marked, and no row is the active one. */
  function frequencyRows(activeSlot: 'A' | 'B'): ServerState {
    const state = structuredClone(pairState(activeSlot)) as unknown as {
      main: { freqHz: number; vfoA: { freqHz: number }; vfoB: { freqHz: number } };
      fieldStatus: Record<string, unknown>;
    };
    state.main.freqHz = activeSlot === 'A' ? state.main.vfoA.freqHz : state.main.vfoB.freqHz;
    for (const path of Object.keys(state.fieldStatus)) {
      if (/^main\.vfo[AB]\.(mode|filterNum)$/.test(path)) delete state.fieldStatus[path];
    }
    return state as unknown as ServerState;
  }
  /** Every enabled control that would choose this VFO. */
  const offers = (letter: 'A' | 'B') => [...target.querySelectorAll<HTMLButtonElement>(
    `[data-standard-select-vfo="${letter}"], [data-vfo-select-absolute="${letter}"], `
    + `[data-vfo-select][data-vfo-slot="${letter}"], [data-vfo-slot="${letter}"] [data-vfo-select]`,
  )].filter((node) => !node.disabled);

  it('a press on a marked frequency row is one command, whether or not its VFO is the named one', () => {
    vi.useFakeTimers();
    h.caps = pairCaps({ vfoReadback: 'none' });
    const show: [string, () => unknown, number][] = [
      // The text key, the row and the two placed keys.
      ['standard and placed', () => place(), 4],
      ['sdr', () => render('sdr'), 2],
      ['semantic', () => render('semantic'), 2],
    ];
    for (const [name, mountIt, copies] of show) {
      h.state = frequencyRows('A');
      mountIt();
      expect(target.querySelector('[data-vfo-selected-slot="true"]')?.getAttribute('data-vfo-slot'), name).toBe('A');
      // The named VFO: the mark it already has is no confirmation.
      const named = offers('A');
      for (const node of named) press(node);
      expect(commands(), name).toEqual([['set_vfo', { vfo: 'A' }]]);
      expect(named, name).toHaveLength(copies);
      vi.advanceTimersByTime(2500);
      flushSync();
      // The other one: its mark ends the wait.
      const other = offers('B');
      for (const node of other) press(node);
      expect(commands(), name).toEqual([['set_vfo', { vfo: 'A' }], ['set_vfo', { vfo: 'B' }]]);
      expect(other, name).toHaveLength(copies);
      h.state = frequencyRows('B');
      publish();
      expect(offers('A'), name).toHaveLength(copies);
      vi.mocked(sendCommand).mockClear();
      unmount(component!);
      component = null;
      target.remove();
    }
  });

  // The server's own documents: A is confirmed while the readout shows B's
  // frequency, so no letter is marked until the frequencies agree again.
  it('only a reading newer than the press ends the wait', () => {
    vi.useFakeTimers();
    const entry = goldenFile.G7250 as unknown as {
      connectedLanCapabilities: unknown; connectedLanAbsoluteConfirmedMismatch: { data: ServerState };
    };
    h.caps = validateCapabilities(structuredClone(entry.connectedLanCapabilities));
    h.state = structuredClone(entry.connectedLanAbsoluteConfirmedMismatch.data);
    place();
    /** The next document, in which only these leaves were read again. */
    const read = (leaves: { freqHz?: number; activeSlot?: 'A' | 'B' }) => {
      const next = structuredClone(h.state) as ServerState;
      Object.assign(next.main!, leaves);
      for (const leaf of Object.keys(leaves)) {
        const status = next.fieldStatus![`main.${leaf}`];
        status.lastObservedMonotonic = status.lastObservedMonotonic! + 1;
      }
      h.state = next;
      publish();
    };
    const placed = target.querySelector('[data-vfo-place="first"]')!;
    expect(lit(placed)).toEqual([]);

    press(key('first', 'A'));
    read({ freqHz: 7_100_000 });
    // The old confirmation marks A again, and every copy still waits.
    expect(lit(placed)).toEqual(['A']);
    expect(offers('A')).toEqual([]);
    press(key('second', 'A'));
    expect(commands()).toEqual([['set_vfo', { vfo: 'A' }]]);
    // The same letter, confirmed again.
    read({ activeSlot: 'A' });
    expect(key('second', 'A').disabled).toBe(false);

    // An ordinary switch: the letter and its reading come in one document,
    // and the wait ends with it, not with the time.
    press(key('second', 'B'));
    expect(offers('B')).toEqual([]);
    read({ activeSlot: 'B', freqHz: 1_825_000 });
    expect(lit(placed)).toEqual(['B']);
    expect(key('second', 'B').disabled).toBe(false);
    expect(commands()).toEqual([['set_vfo', { vfo: 'A' }], ['set_vfo', { vfo: 'B' }]]);
  });

  // A RigPlane rigctld in front of an X6200 answers its cached letter: after B
  // is chosen on the front panel every poll still says A, freshly.
  it('an outdated letter of a daemon can be corrected, with one command until its next answer', () => {
    vi.useFakeTimers();
    h.caps = pairCaps({ model: 'X6200', vfoScheme: 'single', capabilities: ['vfo'], vfoSelect: true });
    place();
    const poll = () => { h.state = pairState('A'); publish(); };
    for (const first of [0, 1, 2]) {
      poll();
      expect(lit(target.querySelector('[data-vfo-place="first"]')!)).toEqual(['A']);
      // The text key and the two placed keys.
      const keys = offers('A');
      expect(keys).toHaveLength(3);
      press(keys[first]);
      for (const elapsed of [0, 1000, 1499]) {
        vi.advanceTimersByTime(elapsed);
        // The answer from before the press, delivered again.
        publish();
        expect(offers('A')).toEqual([]);
        for (const node of keys) press(node);
      }
      expect(commands()).toEqual([['set_vfo', { vfo: 'A' }]]);
      vi.mocked(sendCommand).mockClear();
      // The next answer names A as well.
      poll();
      expect(offers('A')).toHaveLength(3);
    }
  });

  it('a single readout ends the wait as soon as its daemon names the other VFO', () => {
    h.caps = pairCaps({ vfoScheme: 'single', capabilities: ['vfo'], vfoSelect: true });
    place();
    expect(lit(target.querySelector('[data-vfo-place="first"]')!)).toEqual(['A']);
    press(key('first', 'B'));
    expect(offers('B')).toEqual([]);
    h.state = pairState('B');
    publish();
    expect(lit(target.querySelector('[data-vfo-place="second"]')!)).toEqual(['B']);
    // The text key and the two placed keys.
    expect(offers('A')).toHaveLength(3);
    expect(commands()).toEqual([['set_vfo', { vfo: 'B' }]]);
  });

  it('only the Standard bridge keeps the key of the named VFO off', () => {
    place();
    expect(standardKey('A').disabled).toBe(true);
    expect([key('first', 'A').disabled, key('second', 'A').disabled]).toEqual([false, false]);
  });

  it.each([
    ['another connection', () => { h.controlSession = { state: 'connected', epoch: 2 }; }],
    ['another radio', () => { h.caps = pairCaps({ model: 'next radio', providerGeneration: 2 }); }],
  ])('%s owes no answer to an earlier press', (_name, change) => {
    place();
    press(key('first', 'B'));
    expect(key('second', 'B').disabled).toBe(true);
    change();
    publish();
    expect(everyKey('B').map((node) => node.disabled)).toEqual([false, false, false]);
  });

  it('adding, moving or removing a copy sends nothing, keeps the wait and repeats no id', () => {
    const props = place();
    press(key('second', 'B'));
    vi.mocked(sendCommand).mockClear();
    for (const places of [['second', 'first'], ['third', 'second', 'first'], ['third']]) {
      props.vfoPlaces = places;
      flushSync();
      const ids = [...target.querySelectorAll('[id]')].map((node) => node.id);
      expect(new Set(ids).size).toBe(ids.length);
      for (const name of places) {
        const node = key(name, 'B');
        expect(node.disabled).toBe(true);
        const reason = node.closest('[data-vfo-place]')!.querySelector(`[id="${node.getAttribute('aria-describedby')}"]`);
        expect(reason?.textContent).toBe(t('core.vfo.select.pendingReason'));
      }
    }
    expect(sendCommand).not.toHaveBeenCalled();
  });
});

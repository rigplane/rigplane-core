/**
 * MOR-2855 — the amber LCD faces take their TX look from the managed TX
 * snapshot (safety invariant R9), never from the `state.ptt` echo.
 *
 * `state.ptt` is a readback echo: while the PTT reading is stale the server
 * keeps publishing the last value (`ptt: true` with a stale fieldStatus),
 * and after a reconnect it publishes `null` even while Core still owes an
 * unconfirmed release. The three scenarios pin both failure directions on
 * the mounted faces:
 *
 *  - stale echo, nothing keyed: the echo says TX, the managed snapshot is
 *    idle → no TX look;
 *  - release owed, echo gone: the echo is unobserved, the managed snapshot
 *    owes a release → TX look;
 *  - confirmed TX, echo RX: the managed snapshot confirms TX while the
 *    echo reads RX → TX look.
 *
 * Mounts the real `AmberCockpit`/`AmberScope` trees against the real
 * `panel-props` projections; the adapter/runtime seams and the managed TX
 * controller are mocked to feed a controlled `ServerState` and a controlled
 * server TX projection (the `ManagedAppTxHarness` shape the LcdLayout tests
 * use).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { ServerState } from '$lib/types/state';
import {
  ManagedAppTxHarness,
  type ManagedAppTxServerSnapshot,
} from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import type { ControlSessionSnapshot } from '$lib/runtime/frontend-runtime';

const txHarness = new ManagedAppTxHarness();

const faceProps = vi.hoisted(() => ({
  value: {
    radioState: null as ServerState | null,
    caps: null as Record<string, unknown> | null,
    hasCapability: (_name: string) => false,
    hasAudioFft: false,
    hasDualReceiver: false,
  },
}));

vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveAmberCockpitProps: () => faceProps.value,
  deriveAmberScopeProps: () => faceProps.value,
  deriveAmberTelemetryProps: () => ({ vdRaw: null, idRaw: null }),
  getAmberCockpitHandlers: () => ({ onTuningChange: vi.fn() }),
  getVfoHandlers: () => ({ onFreqChange: vi.fn(), onModeChange: vi.fn() }),
  bindVfoTunerContext: () => ({ read: vi.fn(() => ({ view: null })) }),
}));

vi.mock('$lib/runtime/adapters/qsy-history-adapter', () => ({
  deriveQsyRecent: () => [],
}));

vi.mock('$lib/runtime/frontend-runtime', async () => {
  const { ScopeStream } = await import('$lib/runtime/scope-stream');
  const scopeStream = new ScopeStream({ subscribe: () => () => {}, close() {} },
    { source: 'audio_fft', sourceId: 'audio_fft', epoch: 1 }, 'borrowed');
  return {
    presentationResources: { acquire: vi.fn(() => ({})), release: vi.fn() },
    runtime: {
      send: vi.fn(),
      controlSession: Object.freeze({ state: 'disconnected', epoch: -1 }) satisfies ControlSessionSnapshot,
      scope: { stream: () => scopeStream,
        registerPresentationDriver: vi.fn(),
      },
    },
  };
});

vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => txHarness.controller,
}));

import AmberCockpit from '../AmberCockpit.svelte';
import AmberScope from '../AmberScope.svelte';

let component: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;

// A TX-capable radio: the TX chip is gated on `hasTx` alone, so it stays
// rendered in every scenario below.
const TX_CAPS = { tx: true, capabilities: [] };

const FACES = ['cockpit', 'scope'] as const;
type Face = (typeof FACES)[number];

function baseReceiver() {
  return {
    freqHz: 14_074_000, mode: 'USB', filter: 1, dataMode: 0, sMeter: 0,
    att: 0, preamp: 0, nb: false, nr: false, afLevel: 128, rfGain: 255,
    squelch: 0, agc: 2,
  };
}

function radioState(overrides: Record<string, unknown> = {}): ServerState {
  return {
    active: 'MAIN',
    main: baseReceiver(),
    sub: baseReceiver(),
    ...overrides,
  } as unknown as ServerState;
}

// MOR-5759 review: the tuning leaves are typed against the state contract
// (a `Pick`, not loose keys), so a misspelled leaf or a wrong value — a
// number where the name goes — is a type error here, not a silent fixture bug.
type MemoryTuning = Pick<ServerState, 'tuningSource' | 'memoryChannel' | 'memoryChannelName'>;

// Owner-observed FTX-1 state (2026-12-17): memory mode, channel 25 "Cape Coral".
const MEMORY: MemoryTuning = { tuningSource: 'memory', memoryChannel: 25, memoryChannelName: 'Cape Coral' };

/** The base state in the given tuning mode. */
function tuningState(memory: MemoryTuning): ServerState {
  return { ...radioState(), ...memory };
}

const tags = (root: HTMLElement) => Array.from(root.querySelectorAll('[data-memory-tag]'));

// The server's stale-echo shape: the last PTT value stays published while
// the reading itself is stale (owner ruling R29 — stale-but-observed stays
// available, so the old chip gate did NOT hide it either).
const STALE_PTT_STATUS = {
  storePath: 'global.tx_state.ptt',
  observed: true,
  freshness: 'stale',
  availability: 'stale',
};

function mountFace(face: Face, state: ServerState | null, dual = false): HTMLDivElement {
  faceProps.value = {
    radioState: state,
    caps: TX_CAPS,
    hasCapability: () => false,
    hasAudioFft: false,
    hasDualReceiver: dual,
  };
  target = document.createElement('div');
  document.body.appendChild(target);
  component = mount(face === 'cockpit' ? AmberCockpit : AmberScope, { target });
  flushSync();
  return target;
}

function lcdRoot(target: HTMLDivElement): Element {
  const root = target.querySelector('.amber-lcd');
  if (!root) throw new Error('LCD root did not mount');
  return root;
}

function txChip(target: HTMLDivElement): HTMLElement | undefined {
  return Array.from(target.querySelectorAll<HTMLElement>('.lcd-ind'))
    .find((el) => el.textContent?.trim() === 'TX');
}

function resetManagedTx(snapshot: ManagedAppTxServerSnapshot): void {
  txHarness.reset(snapshot);
}

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  component = undefined;
});

afterEach(async () => {
  if (component) await unmount(component);
  component = undefined;
  target.remove();
  vi.unstubAllGlobals();
});

describe('Amber LCD main VFO shows the memory channel (MOR-5759)', () => {
  it.each(FACES)('shows the number and the name on VFO A in memory mode, drawn by the shared unit (%s)', (face) => {
    const root = mountFace(face, tuningState(MEMORY), true);
    expect(tags(root)).toHaveLength(1);
    const tag = tags(root)[0];
    expect(tag.textContent?.trim()).toBe('MEM 25 · Cape Coral');
    // What proves it is the shared `MemoryTag`, not the face's own text
    // (MOR-5853): the unit names the form it chose and carries the full text
    // as its title.
    expect(tag.getAttribute('data-memory-tag-form')).toBe('full');
    expect(tag.getAttribute('title')).toBe('MEM 25 · Cape Coral');
    // VFO A is MAIN; the sub VFO's row (B) never carries it.
    expect(tag.closest('.lcd-vfo-a, .vfo-row:not(.vfo-row-b)')).not.toBeNull();
    expect(root.querySelector('.lcd-vfo-b [data-memory-tag], .vfo-row-b [data-memory-tag]')).toBeNull();
  });

  it.each(FACES)('shows only the number when the radio sent no name (%s)', (face) => {
    const root = mountFace(face, tuningState({ ...MEMORY, memoryChannelName: null }));
    expect(tags(root)[0].textContent?.trim()).toBe('MEM 25');
  });

  it.each(FACES)('draws no tag in VFO mode (%s)', (face) => {
    const root = mountFace(face, tuningState({ tuningSource: 'vfo', memoryChannel: null, memoryChannelName: null }), true);
    expect(tags(root)).toHaveLength(0);
    expect(lcdRoot(root).textContent).not.toContain('MEM');
  });
});

describe('Amber LCD memory tag placement (MOR-5853)', () => {
  // What jsdom can see of the layout: the structure the face's CSS is
  // written against. The geometry itself (which form fits which width) is
  // the `MemoryTag` unit's own test; the declared CSS contract — the digits
  // are never shrunk or wrapped for a badge, the tag box alone gives way —
  // is stated beside the rules in each face's `<style>`.
  const A_ROW = '.lcd-vfo-a, .vfo-row:not(.vfo-row-b)';

  it.each(FACES)('the tag is a badge of the main VFO row, beside the mode and band boxes (%s)', (face) => {
    const root = mountFace(face, tuningState(MEMORY));
    const tag = tags(root)[0];
    const box = tag!.closest('.vfo-mem-box')!;
    const badges = box.parentElement!;
    expect(badges.classList.contains('vfo-badges')).toBe(true);
    expect(badges.closest(A_ROW)).not.toBeNull();
    // It shares the other badges' box: the digits' box is a sibling of that
    // box, never the tag's own container.
    expect(tag!.closest('.vfo-freq')).toBeNull();
    expect(badges.parentElement!.querySelector('.vfo-freq')).not.toBeNull();
  });

  it.each(FACES)('a row that carries the tag gets no layout class of its own: nothing wraps (%s)', (face) => {
    const root = mountFace(face, tuningState(MEMORY), true);
    // The round-1 `has-memory-tag` wrapping hack is gone.
    expect(root.querySelector('.has-memory-tag')).toBeNull();
  });
});

describe('Amber LCD TX truth follows the managed TX snapshot, not state.ptt (MOR-2855, R9)', () => {
  it.each(FACES)('stale ptt echo with an idle managed snapshot shows no TX look (%s)', (face) => {
    // Managed snapshot idle: radioTx unknown, txRisk none.
    resetManagedTx({ intent: 'rx', observedPtt: 'unknown', releaseRequired: false });
    const mounted = mountFace(face, radioState({
      ptt: true,
      fieldStatus: { ptt: { ...STALE_PTT_STATUS } },
    }));
    expect(lcdRoot(mounted).classList.contains('tx-active')).toBe(false);
    const chip = txChip(mounted);
    expect(chip).toBeDefined();
    expect(chip?.classList.contains('active')).toBe(false);
  });

  it.each(FACES)('an owed release with the echo gone keeps the TX look (%s)', (face) => {
    // Managed snapshot: phase releasing, radioTx unknown, txRisk uncertain,
    // release owed. The server state's ptt is unobserved (null) — the
    // post-reconnect echo shape. MOR-5457: the chip reads explicitly
    // uncertain (`TX…`, no confirmed-TX variant), never as confirmed TX.
    resetManagedTx({ intent: 'rx', observedPtt: 'unknown', releaseRequired: true });
    const mounted = mountFace(face, radioState({ ptt: null }));
    expect(lcdRoot(mounted).classList.contains('tx-active')).toBe(true);
    const chip = Array.from(mounted.querySelectorAll<HTMLElement>('.lcd-ind'))
      .find((el) => el.textContent?.trim() === 'TX…');
    expect(chip).toBeDefined();
    expect(chip?.classList.contains('active')).toBe(true);
    expect(chip?.classList.contains('ind-tx')).toBe(false);
    expect(txChip(mounted)).toBeUndefined();
  });

  it.each(FACES)('a confirmed managed TX wins over a ptt echo that reads RX (%s)', (face) => {
    // Managed snapshot: radioTx on, txRisk confirmed-on — while the echo
    // publishes ptt false, proving the echo is ignored in both directions.
    resetManagedTx({ intent: 'ptt', observedPtt: 'on', releaseRequired: false });
    const mounted = mountFace(face, radioState({ ptt: false }));
    expect(lcdRoot(mounted).classList.contains('tx-active')).toBe(true);
    const chip = txChip(mounted);
    expect(chip).toBeDefined();
    expect(chip?.classList.contains('active')).toBe(true);
  });
});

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
import { readFileSync } from 'node:fs';
import path from 'node:path';
import type { ServerState } from '$lib/types/state';
import {
  ManagedAppTxHarness,
  type ManagedAppTxServerSnapshot,
} from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';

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
let removeFaceStyle: (() => void) | undefined;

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

function mountFace(face: Face, state: ServerState | null): HTMLDivElement {
  faceProps.value = {
    radioState: state,
    caps: TX_CAPS,
    hasCapability: () => false,
    hasAudioFft: false,
    hasDualReceiver: false,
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
  removeFaceStyle?.();
  removeFaceStyle = undefined;
  vi.unstubAllGlobals();
});

// MOR-5759 review: jsdom does not inject a mounted Svelte component's scoped
// `<style>` (precedent: `ModePanel.isolated.test.ts`), but it does parse a
// literal `<style>` placed in the document. The REAL face CSS is read off disk
// and injected, and the declared layout contract is read back through
// `getComputedStyle` on the mounted face. `:global(x)` is unwrapped the way
// the Svelte compiler unwraps it.
function injectFaceStyle(face: Face): () => void {
  const file = face === 'cockpit' ? 'AmberCockpit' : 'AmberScope';
  const source = readFileSync(
    path.resolve(process.cwd(), `src/components-v2/panels/lcd/${file}.svelte`),
    'utf8',
  );
  const css = source
    .slice(source.indexOf('<style>') + '<style>'.length, source.lastIndexOf('</style>'))
    .replace(/:global\(([^)]*)\)/g, '$1');
  const style = document.createElement('style');
  style.textContent = css;
  document.head.appendChild(style);
  return () => style.remove();
}

describe('Amber LCD main VFO shows the memory channel (MOR-5759)', () => {
  it.each(FACES)('shows the number and the name on VFO A in memory mode (%s)', (face) => {
    const root = mountFace(face, tuningState(MEMORY));
    expect(tags(root)).toHaveLength(1);
    expect(tags(root)[0].textContent?.trim()).toBe('MEM 25 · Cape Coral');
  });

  it.each(FACES)('shows only the number when the radio sent no name (%s)', (face) => {
    const root = mountFace(face, tuningState({ ...MEMORY, memoryChannelName: null }));
    expect(tags(root)[0].textContent?.trim()).toBe('MEM 25');
  });

  it.each(FACES)('draws no tag in VFO mode (%s)', (face) => {
    const root = mountFace(face, tuningState({ tuningSource: 'vfo', memoryChannel: null, memoryChannelName: null }));
    expect(tags(root)).toHaveLength(0);
    expect(lcdRoot(root).textContent).not.toContain('MEM');
  });
});

describe('Amber LCD memory tag layout contract (MOR-5759)', () => {
  // Pins the DECLARED contract only: jsdom lays nothing out, so the real
  // geometry (no truncation of `MEM 25 · Cape Coral`, the digits unclipped at
  // narrow widths) was not measured here.
  it.each(FACES)('gives the tag the whole badges line and never the digits (%s)', (face) => {
    removeFaceStyle = injectFaceStyle(face);
    const root = mountFace(face, tuningState(MEMORY));
    const tag = tags(root)[0];
    const row = tag.closest('.has-memory-tag');
    const badges = tag.parentElement!;
    const freq = root.querySelector('.vfo-freq')!;
    const style = (el: Element) => getComputedStyle(el);

    // The row that carries the tag may wrap, and so may its badges box.
    expect(row).not.toBeNull();
    expect(style(row!).display).toBe('flex');
    expect(style(row!).flexWrap).toBe('wrap');
    expect(style(badges).flexWrap).toBe('wrap');
    expect(style(badges).flexShrink).toBe('1');

    // No fixed ch cap below the label: the badge takes the whole badges line
    // and is the item that gives way; only a really long name ends in an
    // ellipsis, at that width.
    expect(style(tag).maxWidth).toBe('100%');
    expect(style(tag).minWidth).toBe('0px');
    expect(style(tag).flexShrink).toBe('1');
    expect(style(tag).whiteSpace).toBe('nowrap');
    expect(style(tag).overflow).toBe('hidden');
    expect(style(tag).textOverflow).toBe('ellipsis');

    // The frequency is never squeezed by the badge.
    expect(style(freq).flexShrink).toBe('0');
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

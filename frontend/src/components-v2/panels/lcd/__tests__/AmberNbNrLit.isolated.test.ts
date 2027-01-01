/**
 * MOR-6586: NB/NR chips light only from the reported on/off state.
 *
 * Radios keep a noise-blanker / noise-reduction level while the function is
 * off, so `(nb ?? false) || (nbLevel ?? 0) > 0` lit the chip (and printed the
 * level) for an OFF function. The chips must light, and print the level,
 * only when the reported on/off state (`nb` / `nr`) is true; the level alone
 * — and an unread on/off state — never lights them.
 *
 * Mounts the real `AmberCockpit` / `AmberScope` trees; only the
 * runtime/adapter seams are mocked to feed a controlled `ServerState`
 * (mirrors `AmberPanels.honesty-migration.isolated.test.ts`). Receivers are
 * built from the typed `ReceiverStatePublic`, not free-form objects.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import type { ReceiverStatePublic, ServerState } from '$lib/types/state';
import type { ControlSessionSnapshot } from '$lib/runtime/frontend-runtime';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';

// MOR-2855: both faces read the App-owned managed TX controller for their TX
// look; the harness provides it the way the LcdLayout tests do.
const txHarness = new ManagedAppTxHarness();

const cockpitProps = vi.hoisted(() => ({
  value: {
    radioState: null as ServerState | null,
    caps: null,
    hasCapability: (_name: string) => true,
    hasAudioFft: false,
    hasDualReceiver: false,
  },
}));

const scopeProps = vi.hoisted(() => ({
  value: {
    radioState: null as ServerState | null,
    caps: null,
    hasCapability: (_name: string) => true,
    hasAudioFft: false,
    hasDualReceiver: false,
  },
}));

const nbNrCaps = {
  capabilities: ['nb', 'nr'],
  modes: ['USB', 'LSB'],
  filters: [],
} as any;

vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveAmberCockpitProps: () => cockpitProps.value,
  deriveAmberScopeProps: () => scopeProps.value,
  deriveAmberTelemetryProps: () => ({ vdRaw: null, idRaw: null }),
  getAmberCockpitHandlers: () => ({ onTuningChange: vi.fn() }),
  getVfoHandlers: () => ({ onFreqChange: vi.fn(), onModeChange: vi.fn() }),
  bindVfoTunerContext: () => ({ read: vi.fn(() => ({ view: null })) }),
}));

vi.mock('$lib/runtime/adapters/qsy-history-adapter', () => ({
  deriveQsyRecent: () => [],
}));

vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => txHarness.controller,
}));

vi.mock('$lib/runtime/frontend-runtime', async () => {
  const { ScopeStream } = await import('$lib/runtime/scope-stream');
  const scopeStream = new ScopeStream({ subscribe: () => () => {}, close() {} },
    { source: 'audio_fft', sourceId: 'audio_fft', epoch: 1 }, 'borrowed');
  return {
    presentationResources: { acquire: vi.fn(() => ({})), release: vi.fn() },
    runtime: {
      controlSession: Object.freeze({ state: 'disconnected', epoch: -1 }) satisfies ControlSessionSnapshot,
      send: vi.fn(),
      scope: { stream: () => scopeStream,
        registerPresentationDriver: vi.fn(),
      },
    },
  };
});

import AmberCockpit from '../AmberCockpit.svelte';
import AmberScope from '../AmberScope.svelte';

// ── Helpers ─────────────────────────────────────────────────────────────────

let components: ReturnType<typeof mount>[] = [];

function baseReceiver(overrides: Partial<ReceiverStatePublic> = {}): ReceiverStatePublic {
  return {
    freqHz: 14_074_000,
    mode: 'USB',
    filter: 1,
    dataMode: 0,
    att: 0,
    preamp: 0,
    nb: false,
    nr: false,
    afLevel: 128,
    rfGain: 255,
    squelch: 0,
    sMeter: 0,
    agc: 2,
    ...overrides,
  };
}

const fresh = {
  storePath: 'fixture', observed: true, freshness: 'fresh', availability: 'available',
} as const;

function nbNrState(mainNb: Partial<ReceiverStatePublic>): ServerState {
  const receiver = baseReceiver(mainNb);
  return {
    active: 'MAIN',
    main: receiver,
    sub: baseReceiver(mainNb),
    fieldStatus: {
      'main.nb': fresh,
      'main.nr': fresh,
      'sub.nb': fresh,
      'sub.nr': fresh,
    },
  } as unknown as ServerState;
}

function mountCockpit(state: ServerState | null) {
  cockpitProps.value = {
    radioState: state,
    caps: nbNrCaps,
    hasCapability: (name: string) => nbNrCaps.capabilities.includes(name),
    hasAudioFft: false,
    hasDualReceiver: false,
  };
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(AmberCockpit, { target });
  flushSync();
  components.push(component);
  return target;
}

function mountScope(state: ServerState | null) {
  scopeProps.value = {
    radioState: state,
    caps: nbNrCaps,
    hasCapability: (name: string) => nbNrCaps.capabilities.includes(name),
    hasAudioFft: false,
    hasDualReceiver: false,
  };
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(AmberScope, { target });
  flushSync();
  components.push(component);
  return target;
}

function chipsStartingWith(target: HTMLElement, prefix: string): HTMLElement[] {
  return Array.from(target.querySelectorAll<HTMLElement>('.lcd-ind'))
    .filter((el) => el.textContent?.trim().startsWith(prefix));
}

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  components = [];
});

afterEach(async () => {
  await Promise.all(components.map((c) => unmount(c)));
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});

// ── Tests ───────────────────────────────────────────────────────────────────

const layouts = {
  AmberCockpit: mountCockpit,
  AmberScope: mountScope,
} as const;

describe.each(Object.entries(layouts))('%s NB/NR lit state (MOR-6586)', (_name, mountPanel) => {
  it('off with a non-zero level: unlit, bare label', () => {
    const target = mountPanel(nbNrState({ nb: false, nbLevel: 50, nr: false, nrLevel: 30 }));

    const nbChips = chipsStartingWith(target, 'NB');
    expect(nbChips.length).toBeGreaterThan(0);
    for (const chip of nbChips) {
      expect(chip.classList.contains('active')).toBe(false);
      expect(chip.textContent?.trim()).toBe('NB');
    }

    const nrChips = chipsStartingWith(target, 'NR');
    expect(nrChips.length).toBeGreaterThan(0);
    for (const chip of nrChips) {
      expect(chip.classList.contains('active')).toBe(false);
      expect(chip.textContent?.trim()).toBe('NR');
    }
  });

  it('on with a level: lit, label carries the level', () => {
    const target = mountPanel(nbNrState({ nb: true, nbLevel: 50, nr: true, nrLevel: 30 }));

    const nbChips = chipsStartingWith(target, 'NB');
    expect(nbChips.length).toBeGreaterThan(0);
    for (const chip of nbChips) {
      expect(chip.classList.contains('active')).toBe(true);
      expect(chip.textContent?.trim()).toBe('NB 50');
    }

    const nrChips = chipsStartingWith(target, 'NR');
    expect(nrChips.length).toBeGreaterThan(0);
    for (const chip of nrChips) {
      expect(chip.classList.contains('active')).toBe(true);
      expect(chip.textContent?.trim()).toBe('NR 30');
    }
  });

  it('off with level 0: unlit, bare label', () => {
    const target = mountPanel(nbNrState({ nb: false, nbLevel: 0, nr: false, nrLevel: 0 }));

    for (const chip of chipsStartingWith(target, 'NB')) {
      expect(chip.classList.contains('active')).toBe(false);
      expect(chip.textContent?.trim()).toBe('NB');
    }
    for (const chip of chipsStartingWith(target, 'NR')) {
      expect(chip.classList.contains('active')).toBe(false);
      expect(chip.textContent?.trim()).toBe('NR');
    }
  });

  it('on/off state absent: unlit, bare label', () => {
    const target = mountPanel(nbNrState({ nb: null, nr: null }));

    const nbChips = chipsStartingWith(target, 'NB');
    expect(nbChips.length).toBeGreaterThan(0);
    for (const chip of nbChips) {
      expect(chip.classList.contains('active')).toBe(false);
      expect(chip.textContent?.trim()).toBe('NB');
    }

    const nrChips = chipsStartingWith(target, 'NR');
    expect(nrChips.length).toBeGreaterThan(0);
    for (const chip of nrChips) {
      expect(chip.classList.contains('active')).toBe(false);
      expect(chip.textContent?.trim()).toBe('NR');
    }
  });
});

/**
 * LCD availability-gating regression tests (MOR-429).
 *
 * Proves the amber-LCD panels honour `fieldStatus.availability`: an
 * indicator (at minimum AGC) is NOT presented as confirmed/active when its
 * backing field is missing/stale. AmberScope is mounted with the real
 * `$lib/state/field-status` resolver and the real `AmberIndStrip` renderer so
 * the gating path is exercised end to end; only the runtime/adapter seams are
 * mocked to feed a controlled `radioState`.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import type { ServerState } from '$lib/types/state';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';

// MOR-2855: AmberScope reads the App-owned managed TX controller for its TX
// look; the harness provides it the way the LcdLayout tests do.
const txHarness = new ManagedAppTxHarness();

// ── Controlled adapter output ───────────────────────────────────────────────

const scopeProps = vi.hoisted(() => ({
  value: {
    radioState: null as ServerState | null,
    caps: null,
    hasCapability: (_name: string) => true,
    hasAudioFft: false,
    hasDualReceiver: false,
  },
}));

vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveAmberScopeProps: () => scopeProps.value,
}));

vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => txHarness.controller,
}));

vi.mock('$lib/runtime', async () => {
  const { ScopeStream } = await import('$lib/runtime/scope-stream');
  const scopeStream = new ScopeStream({ subscribe: () => () => {}, close() {} },
    { source: 'audio_fft', sourceId: 'audio_fft', epoch: 1 }, 'borrowed');
  return {
    runtime: {
      scope: { stream: () => scopeStream, hardwareScopeConnected: false },
      defaultScopeStatus: {
        source: null, available: false, resourceSelected: false, demand: 0,
        lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
      },
    },
  };
});

// panel-props is a presentation-only seam here; AGC gating is driven by the
// real field-status resolver, not these adapters.
//
// MOR-1409 A14: re-pointed from the retired `wiring/state-adapter` mock to
// `$lib/runtime/props/panel-props` (the hardened projection AmberScope now
// imports). Every literal below is re-derived against the real hardened
// contract, not transcribed from the stale one (plan §5 pre-authorization
// wording): `ritOffset`/`xitOffset`/`filterWidth` use the real `NaN`
// "unobserved" sentinel rather than the old fabricated `0`/`2400` defaults.
// None of these three fields are asserted on by the tests in this file
// (AGC-gating only), so the honest values are inert here — updated for
// contract accuracy, not because a test requires it.
//
// MOR-5853: only the adapters listed below are replaced; the rest of the
// module stays real (`importOriginal`), because AmberScope also reads
// `memoryChannelTag` (MOR-5759), which this file has no reason to stub — a
// bare factory makes vitest throw on the first read of an unstubbed export.
vi.mock('$lib/runtime/props/panel-props', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/runtime/props/panel-props')>(),
  toTxProps: () => ({
    voxActive: false, compActive: false, compLevel: 0,
    atuActive: false, atuTuning: false, hasTx: false, hasTuner: false, hasMonitor: false,
  }),
  toRitXitProps: () => ({
    ritActive: false, xitActive: false,
    ritOffset: Number.NaN, xitOffset: Number.NaN,
    hasRit: true, hasXit: true,
  }),
  toVfoOpsProps: () => ({ splitActive: false }),
  toDspProps: () => ({ notchMode: 'off', notchFreq: 0 }),
  toFilterProps: () => ({ filterWidth: Number.NaN, filterWidthMax: 9999, ifShift: 0 }),
  // MOR-1529: AmberScope's preamp indicator now calls the real
  // `formatPreLabel` (profile-data label lookup, falling back to
  // OFF/P{n}) — this file's tests don't assert on the preamp chip, so a
  // faithful-shape stub is enough; the real implementation is covered by
  // AmberLabels.profile-data.isolated.test.ts.
  formatPreLabel: (level: number, labels: Record<string, string>) =>
    labels[String(level)] ?? (level === 0 ? 'OFF' : `P${level}`),
}));

import AmberScope from '../AmberScope.svelte';

// ── Helpers ─────────────────────────────────────────────────────────────────

let components: ReturnType<typeof mount>[] = [];

function baseReceiver() {
  return {
    freqHz: 14_074_000, mode: 'USB', filter: 1, dataMode: 0, sMeter: 0,
    att: 0, preamp: 0, nb: false, nr: false, afLevel: 128, rfGain: 255,
    squelch: 0, agc: 2,
  };
}

function mountScope(state: ServerState | null) {
  scopeProps.value = {
    radioState: state,
    caps: null,
    hasCapability: () => true,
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

function agcChip(target: HTMLElement): HTMLElement | undefined {
  return Array.from(target.querySelectorAll<HTMLElement>('.lcd-ind'))
    .find((el) => el.textContent?.trim().startsWith('AGC'));
}

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  components = [];
  vi.clearAllMocks();
});

afterEach(async () => {
  await Promise.all(components.map((c) => unmount(c)));
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});

// ── Tests ───────────────────────────────────────────────────────────────────

describe('AmberScope availability gating (MOR-429)', () => {
  it('renders an S-meter row for the active receiver when scope is shown', () => {
    const state = {
      active: 'MAIN',
      main: baseReceiver(),
      sub: baseReceiver(),
      fieldStatus: {
        'main.agc': {
          storePath: 'receiver.main.operator_controls.agc',
          observed: true,
          freshness: 'fresh',
          availability: 'available',
        },
      },
    } as unknown as ServerState;

    const target = mountScope(state);
    expect(target.querySelector('.lcd-smeter')).not.toBeNull();
  });

  it('renders AGC as active when the field is observed/available', () => {
    const state = {
      active: 'MAIN',
      main: baseReceiver(),
      sub: baseReceiver(),
      fieldStatus: {
        'main.agc': {
          storePath: 'receiver.main.operator_controls.agc',
          observed: true,
          freshness: 'fresh',
          availability: 'available',
        },
      },
    } as unknown as ServerState;

    const target = mountScope(state);
    const chip = agcChip(target);
    expect(chip).toBeDefined();
    expect(chip?.classList.contains('active')).toBe(true);
  });

  it('suppresses the AGC indicator entirely when agc is missing', () => {
    const state = {
      active: 'MAIN',
      main: baseReceiver(),
      sub: baseReceiver(),
      fieldStatus: {
        'main.agc': {
          storePath: 'receiver.main.operator_controls.agc',
          observed: false,
          freshness: 'unknown',
          availability: 'missing',
        },
      },
    } as unknown as ServerState;

    const target = mountScope(state);
    // No AGC chip → the default MID reading is never presented as confirmed.
    expect(agcChip(target)).toBeUndefined();
  });

  it('presents the AGC indicator with its last value when agc is stale (R29)', () => {
    const state = {
      active: 'MAIN',
      main: baseReceiver(),
      sub: baseReceiver(),
      fieldStatus: {
        'main.agc': {
          storePath: 'receiver.main.operator_controls.agc',
          observed: true,
          freshness: 'stale',
          availability: 'stale',
        },
      },
    } as unknown as ServerState;

    const target = mountScope(state);
    const chip = agcChip(target);
    expect(chip).toBeDefined();
    expect(chip?.classList.contains('active')).toBe(true);
  });
});

/**
 * MOR-7236 — one automatic-step driver per page.
 *
 * The real radio and tuning stores, with a fresh module registry per test.
 * That App mounts it, once for all layouts, is checked in
 * `src/__tests__/presentation-switch-resources.component.test.ts`.
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

const SUPERVISOR_META = 'rigplane-local-supervisor';

type SvelteRuntime = typeof import('svelte');

let tuning: typeof import('$lib/stores/tuning.svelte');
let radio: typeof import('$lib/stores/radio.svelte');
let Driver: typeof import('../TuningStepDriver.svelte')['default'];
let svelte!: SvelteRuntime;
let components: ReturnType<SvelteRuntime['mount']>[] = [];

function removeSupervisorMeta(): void {
  document.querySelector(`meta[name="${SUPERVISOR_META}"]`)?.remove();
}

function advertiseSupervisor(): void {
  const meta = document.createElement('meta');
  meta.name = SUPERVISOR_META;
  document.head.appendChild(meta);
}

async function freshModules(): Promise<void> {
  vi.resetModules();
  // One Svelte runtime per test: the component and mount/flushSync/unmount
  // come from the same fresh registry, or the mount uses a stale runtime
  // and every $effect dies with effect_orphan.
  svelte = await import('svelte');
  tuning = await import('$lib/stores/tuning.svelte');
  radio = await import('$lib/stores/radio.svelte');
  ({ default: Driver } = await import('../TuningStepDriver.svelte'));
}

function setReceiver(mode: string, freqHz: number): void {
  radio.radio.current = { active: 'MAIN', main: { mode, freqHz }, sub: null } as never;
  svelte.flushSync();
}

function mountDriver(): void {
  const t = document.createElement('div');
  document.body.appendChild(t);
  components.push(svelte.mount(Driver, { target: t }));
  svelte.flushSync();
}

function fetchMock(): ReturnType<typeof vi.fn> {
  return globalThis.fetch as unknown as ReturnType<typeof vi.fn>;
}

beforeAll(() => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({ ok: true } as Response)));
});

beforeEach(async () => {
  vi.useFakeTimers();
  localStorage.clear();
  removeSupervisorMeta();
  fetchMock().mockClear();
  components = [];
  await freshModules();
});

afterEach(() => {
  components.forEach((c) => svelte.unmount(c));
  components = [];
  document.body.innerHTML = '';
  removeSupervisorMeta();
  vi.useRealTimers();
});

describe('TuningStepDriver (MOR-7236)', () => {
  it('applies the table default when the mode and frequency become known', () => {
    mountDriver();
    expect(tuning.getTuningStep()).toBe(1_000);
    setReceiver('CW', 14_200_000);
    expect(tuning.getTuningStep()).toBe(100);
  });

  it('does nothing before the mode or frequency is known', () => {
    mountDriver();
    radio.radio.current = { active: 'MAIN', main: { mode: '', freqHz: 14_200_000 }, sub: null } as never;
    svelte.flushSync();
    expect(tuning.getTuningStep()).toBe(1_000);
    radio.radio.current = { active: 'MAIN', main: { mode: 'CW', freqHz: 0 }, sub: null } as never;
    svelte.flushSync();
    expect(tuning.getTuningStep()).toBe(1_000);
  });

  it('does nothing while AUTO is off', () => {
    mountDriver();
    tuning.setAutoStep(false);
    setReceiver('CW', 14_200_000);
    expect(tuning.getTuningStep()).toBe(1_000);
  });

  it('a step pressed while AUTO is off survives a mode change; switching AUTO on applies the current pair', () => {
    mountDriver();
    setReceiver('CW', 14_200_000);
    tuning.setAutoStep(false);
    tuning.setTuningStep(500);
    // A mode change while AUTO is off holds the pressed step.
    setReceiver('USB', 14_200_000);
    expect(tuning.getTuningStep()).toBe(500);
    // Switching AUTO on applies the remembered value of the current pair:
    // hf:ssb has none, so the table default, not the CW press.
    tuning.setAutoStep(true);
    expect(tuning.getTuningStep()).toBe(1_000);
    // Back on CW the remembered press applies again.
    setReceiver('CW', 14_200_000);
    expect(tuning.getTuningStep()).toBe(500);
  });

  it('keeps the step and sends nothing when the driver remounts, as on a layout change', () => {
    advertiseSupervisor();
    mountDriver();
    setReceiver('CW', 14_200_000);
    expect(tuning.getTuningStep()).toBe(100);
    expect(fetchMock()).toHaveBeenCalledTimes(1);
    components.forEach((c) => svelte.unmount(c));
    components = [];
    mountDriver();
    expect(tuning.getTuningStep()).toBe(100);
    expect(fetchMock()).toHaveBeenCalledTimes(1);
  });

  it('restores the manual step when the radio leaves the mode and comes back', () => {
    mountDriver();
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(500);
    setReceiver('CW', 14_200_000);
    expect(tuning.getTuningStep()).toBe(100);
    setReceiver('USB', 14_200_000);
    expect(tuning.getTuningStep()).toBe(500);
  });

  it('sends one PUT per automatic change over the advertised supervisor', () => {
    advertiseSupervisor();
    mountDriver();
    setReceiver('CW', 14_200_000);
    expect(fetchMock()).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock().mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('/api/local/v1/rc28/tuning-step');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body as string)).toEqual({ tuning_step_hz: 100 });
  });
});

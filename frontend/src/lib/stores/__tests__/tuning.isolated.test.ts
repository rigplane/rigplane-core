/**
 * MOR-7236 — one automatic tuning step per page.
 *
 * A manual step set while in a band class and mode family is remembered for
 * that pair; the automatic step applies the remembered value, else the
 * table default. AUTO off means one fixed step everywhere until it is
 * switched on again. This replaces the MOR-1442 expectation that a manual
 * or companion step change disables AUTO — what still holds is that a
 * companion or manual step is NOT lost when the radio re-reports the same
 * mode, or leaves it and comes back.
 *
 * Changed expectations (old -> new, with the reason):
 * - CW default 10 -> 100 Hz (owner's ruling in MOR-7236, was 10).
 * - A manual or companion step no longer disables AUTO (owner's ruling in
 *   MOR-1486/MOR-1515: the choice is remembered for the pair instead).
 * - Re-enabling AUTO restores the remembered step, not the table default.
 * - CW-U/CW-L, RTTY-L/RTTY-U, AM-N, WFM and DATA-* now resolve through
 *   their family (were the 1 kHz default); FM-family DATA follows FM.
 * - No PUT back to the companion after a companion-originated change.
 *
 * Every test below uses a fresh module instance (`vi.resetModules` + a
 * dynamic import), so the in-memory step and remembered map never leak
 * between tests; `localStorage` is cleared the same way, except in the
 * reload tests that seed it first on purpose.
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

const SUPERVISOR_META = 'rigplane-local-supervisor';

let tuning: typeof import('../tuning.svelte');
let radio: typeof import('../radio.svelte');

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
  tuning = await import('../tuning.svelte');
  radio = await import('../radio.svelte');
  radio.radio.current = null;
}

/** Put a mode + frequency on the active receiver of the real radio store. */
function setReceiver(mode: string, freqHz: number, active: 'MAIN' | 'SUB' = 'MAIN'): void {
  radio.radio.current = (
    active === 'SUB'
      ? { active, main: { mode: 'USB', freqHz: 14_200_000 }, sub: { mode, freqHz } }
      : { active, main: { mode, freqHz }, sub: null }
  ) as never;
}

function fetchMock(): ReturnType<typeof vi.fn> {
  return globalThis.fetch as unknown as ReturnType<typeof vi.fn>;
}

beforeAll(() => {
  // Stub fetch before the module's first evaluation: `tuning.svelte.ts`
  // calls `_syncToCompanion` (supervisor-gated) at module top level and on
  // every `_persistState()` call. A dynamic import after the stub is
  // installed guarantees this runs before that top-level call.
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({ ok: true } as Response)));
});

beforeEach(async () => {
  localStorage.clear();
  removeSupervisorMeta();
  fetchMock().mockClear();
  await freshModules();
});

afterEach(() => {
  removeSupervisorMeta();
});

describe('tuning steps list (MOR-7236)', () => {
  it('holds 9_000 and 12_500 in order, and no 6.25 or 8.33 kHz steps', () => {
    expect([...tuning.TUNING_STEPS]).toEqual(
      [10, 50, 100, 250, 500, 1_000, 5_000, 9_000, 10_000, 12_500, 25_000, 100_000],
    );
    expect(tuning.TUNING_STEPS).toContain(9_000);
    expect(tuning.TUNING_STEPS).toContain(12_500);
    expect(tuning.TUNING_STEPS).not.toContain(6_250);
    expect(tuning.TUNING_STEPS).not.toContain(8_330);
  });

  it('steps up and down through 9 kHz and 12.5 kHz in order', () => {
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(5_000);
    expect(tuning.adjustTuningStep('up')).toBe(9_000);
    expect(tuning.adjustTuningStep('up')).toBe(10_000);
    expect(tuning.adjustTuningStep('up')).toBe(12_500);
    expect(tuning.adjustTuningStep('up')).toBe(25_000);
    expect(tuning.adjustTuningStep('down')).toBe(12_500);
    expect(tuning.adjustTuningStep('down')).toBe(10_000);
    expect(tuning.adjustTuningStep('down')).toBe(9_000);
    expect(tuning.adjustTuningStep('down')).toBe(5_000);
  });

  it('ignores a step outside the list', () => {
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(6_250);
    expect(tuning.getTuningStep()).toBe(1_000);
  });
});

describe('automatic step for every mode name in the 13 rig profiles (MOR-7236)', () => {
  // 27 names from `rigs/*.toml` ([modes].list plus [modes.entries]):
  // AM AM-N C4FM C4FM-DN C4FM-VW CW CW-L CW-R CW-U DATA-FM DATA-FM-N
  // DATA-L DATA-U DIG DIGI DV FM FM-N LSB PSK PSK-R RTTY RTTY-L RTTY-R
  // RTTY-U USB WFM. Resolved on plain HF (14.2 MHz, no broadcast band).
  const CASES: Array<[mode: string, stepHz: number]> = [
    ['CW', 100], ['CW-R', 100], ['CW-U', 100], ['CW-L', 100],
    ['USB', 1_000], ['LSB', 1_000],
    ['RTTY', 100], ['RTTY-R', 100], ['RTTY-L', 100], ['RTTY-U', 100],
    ['AM', 1_000], ['AM-N', 1_000],
    ['FM', 25_000], ['FM-N', 25_000], ['WFM', 25_000],
    ['DV', 1_000], ['C4FM', 1_000], ['C4FM-DN', 1_000], ['C4FM-VW', 1_000],
    ['DATA-U', 1_000], ['DATA-L', 1_000], ['DATA-FM', 25_000], ['DATA-FM-N', 25_000],
    ['DIG', 1_000], ['DIGI', 1_000], ['PSK', 1_000], ['PSK-R', 1_000],
  ];

  it.each(CASES)('mode %s resolves to %i Hz on HF', (mode, stepHz) => {
    tuning.driveAutoStep(mode, 14_200_000);
    expect(tuning.getTuningStep()).toBe(stepHz);
  });

  it('an unknown mode uses the default', () => {
    tuning.driveAutoStep('FOO', 14_200_000);
    expect(tuning.getTuningStep()).toBe(1_000);
  });

  it('matches modes case-insensitively', () => {
    tuning.driveAutoStep('usb', 14_200_000);
    expect(tuning.getTuningStep()).toBe(1_000);
    tuning.driveAutoStep('cw-r', 14_200_000);
    expect(tuning.getTuningStep()).toBe(100);
  });

  it('every table row carries a step from the list, and every family x band is covered', () => {
    const bands = ['broadcast', 'hf', 'vhf-up'] as const;
    const families = ['cw', 'ssb', 'rtty', 'am', 'fm', 'dv', 'other'] as const;
    for (const band of bands) {
      for (const family of families) {
        const step = tuning.defaultStepFor(family, band);
        expect(tuning.TUNING_STEPS as readonly number[]).toContain(step);
      }
    }
    expect(tuning.TUNING_STEP_TABLE).toHaveLength(bands.length * families.length);
  });

  it('keeps the owner-ruled CW 100 Hz and SSB 1 kHz defaults in every band', () => {
    for (const band of ['broadcast', 'hf', 'vhf-up'] as const) {
      expect(tuning.defaultStepFor('cw', band)).toBe(100);
      expect(tuning.defaultStepFor('ssb', band)).toBe(1_000);
    }
  });
});

describe('band classes (MOR-7236)', () => {
  it.each([
    [198_000, 'broadcast'], // LW
    [1_000_000, 'broadcast'], // MW
    [9_500_000, 'broadcast'], // 31 m shortwave broadcast
    [14_200_000, 'hf'],
    [29_999_999, 'hf'],
    [30_000_000, 'vhf-up'],
    [144_000_000, 'vhf-up'],
  ])('frequency %i Hz is %s', (freqHz, band) => {
    expect(tuning.resolveBandClass(freqHz)).toBe(band);
  });

  it('remembers per band class: the same mode follows each band separately', () => {
    setReceiver('FM', 14_200_000);
    tuning.setTuningStep(5_000);
    // Same mode on VHF has no memory yet — the table default applies.
    tuning.driveAutoStep('FM', 145_000_000);
    expect(tuning.getTuningStep()).toBe(25_000);
    // Back on HF the manual choice is still there.
    tuning.driveAutoStep('FM', 14_200_000);
    expect(tuning.getTuningStep()).toBe(5_000);
  });
});

describe('remembered manual steps (MOR-7236, replaces the MOR-1442 auto-off)', () => {
  it('a manual step no longer switches AUTO off', () => {
    setReceiver('USB', 14_200_000);
    expect(tuning.isAutoStep()).toBe(true);
    tuning.setTuningStep(500);
    expect(tuning.getTuningStep()).toBe(500);
    expect(tuning.isAutoStep()).toBe(true);
  });

  it('a manual step survives the radio re-reporting the same mode', () => {
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(5_000);
    tuning.driveAutoStep('USB', 14_200_000);
    expect(tuning.getTuningStep()).toBe(5_000);
  });

  it('a manual step survives leaving the mode and coming back', () => {
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(500);
    tuning.driveAutoStep('CW', 14_200_000);
    expect(tuning.getTuningStep()).toBe(100);
    tuning.driveAutoStep('USB', 14_200_000);
    expect(tuning.getTuningStep()).toBe(500);
  });

  it('modes without a manual choice keep following the table default', () => {
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(500);
    tuning.driveAutoStep('CW', 14_200_000);
    expect(tuning.getTuningStep()).toBe(100);
    tuning.driveAutoStep('USB', 14_200_000);
    expect(tuning.getTuningStep()).toBe(500);
  });

  it('AUTO off freezes one fixed step everywhere until it is switched back on', () => {
    setReceiver('USB', 14_200_000);
    tuning.setAutoStep(false);
    tuning.driveAutoStep('CW', 14_200_000);
    expect(tuning.getTuningStep()).toBe(1_000);
    setReceiver('CW', 14_200_000);
    tuning.setTuningStep(5_000);
    tuning.driveAutoStep('FM', 145_000_000);
    expect(tuning.getTuningStep()).toBe(5_000);
    tuning.setAutoStep(true);
    // Back on: the remembered choice for the current pair applies.
    expect(tuning.getTuningStep()).toBe(5_000);
  });

  it('re-enabling AUTO restores the remembered step, not the table default', () => {
    setReceiver('AM', 14_200_000);
    tuning.setTuningStep(50);
    tuning.setAutoStep(false);
    tuning.setAutoStep(true);
    expect(tuning.isAutoStep()).toBe(true);
    expect(tuning.getTuningStep()).toBe(50);
  });
});

describe('companion steps (MOR-7236)', () => {
  it('a companion step behaves like the browser STEP control: remembered, AUTO stays on', () => {
    setReceiver('USB', 14_200_000);
    expect(tuning.isAutoStep()).toBe(true);
    tuning.setTuningStepFromCompanion(5_000);
    expect(tuning.getTuningStep()).toBe(5_000);
    expect(tuning.isAutoStep()).toBe(true);
    // The mode-driven path restores it after leaving and coming back.
    tuning.driveAutoStep('CW', 14_200_000);
    tuning.driveAutoStep('USB', 14_200_000);
    expect(tuning.getTuningStep()).toBe(5_000);
  });

  it('ignores a companion step outside the list', () => {
    setReceiver('USB', 14_200_000);
    tuning.setTuningStepFromCompanion(6_250);
    expect(tuning.getTuningStep()).toBe(1_000);
  });

  it('a companion echo matching the current step is a no-op', () => {
    setReceiver('USB', 14_200_000);
    tuning.setTuningStepFromCompanion(1_000);
    expect(tuning.getTuningStep()).toBe(1_000);
    expect(tuning.isAutoStep()).toBe(true);
  });

  it('does not PUT the step back after a companion change, but stores it locally', () => {
    advertiseSupervisor();
    setReceiver('USB', 14_200_000);
    tuning.setTuningStepFromCompanion(5_000);
    expect(fetchMock()).not.toHaveBeenCalled();
    expect(localStorage.getItem('rigplane.tuning-step-hz')).toBe('5000');
  });

  it('PUTs one request per real browser-side change', () => {
    advertiseSupervisor();
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(500);
    expect(fetchMock()).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock().mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('/api/local/v1/rc28/tuning-step');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body as string)).toEqual({ tuning_step_hz: 500 });
  });

  it('an automatic step change PUTs once, and a no-op drive sends nothing', () => {
    advertiseSupervisor();
    tuning.driveAutoStep('CW', 14_200_000);
    expect(fetchMock()).toHaveBeenCalledTimes(1);
    tuning.driveAutoStep('CW', 14_200_000);
    expect(fetchMock()).toHaveBeenCalledTimes(1);
  });
});

describe('remembered steps persist in localStorage (MOR-7236)', () => {
  it('a reload keeps the remembered 9 kHz and 12.5 kHz steps', async () => {
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(9_000);
    setReceiver('FM', 145_000_000);
    tuning.setTuningStep(12_500);
    // Reload: fresh modules over the kept storage.
    await freshModules();
    expect(tuning.getTuningStep()).toBe(12_500);
    expect(tuning.resolveAutoStep('USB', 14_200_000)).toBe(9_000);
    expect(tuning.resolveAutoStep('FM', 145_000_000)).toBe(12_500);
  });

  it('existing stored step and auto keys keep working with no remembered map', async () => {
    localStorage.setItem('rigplane.tuning-step-hz', '5000');
    localStorage.setItem('rigplane.tuning-step-auto', 'false');
    await freshModules();
    expect(tuning.getTuningStep()).toBe(5_000);
    expect(tuning.isAutoStep()).toBe(false);
  });

  it('a stored step outside the list falls back to the default', async () => {
    localStorage.setItem('rigplane.tuning-step-hz', '6250');
    await freshModules();
    expect(tuning.getTuningStep()).toBe(1_000);
  });
});

describe('remembered map validation (MOR-7236)', () => {
  it.each([
    ['not json', {}],
    ['[1, 2]', {}],
    ['null', {}],
    ['{"hf:ssb": 999}', {}],
    ['{"xx:ssb": 1000}', {}],
    ['{"hf:zz": 1000}', {}],
    ['{"hf:ssb": "1000"}', {}],
  ])('ignores the stored map %s', (raw, expected) => {
    expect(tuning.parseRememberedSteps(raw)).toEqual(expected);
  });

  it('keeps valid entries and drops only the bad ones', () => {
    expect(tuning.parseRememberedSteps('{"hf:ssb": 1000, "hf:xx": 500, "vhf-up:fm": 25000}')).toEqual({
      'hf:ssb': 1000,
      'vhf-up:fm': 25000,
    });
  });

  it('unavailable storage is not an error', () => {
    const spy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('denied');
    });
    try {
      setReceiver('USB', 14_200_000);
      expect(() => tuning.setTuningStep(500)).not.toThrow();
      expect(tuning.getTuningStep()).toBe(500);
    } finally {
      spy.mockRestore();
    }
  });
});

describe('unknown, stale and link-down inputs (MOR-7236)', () => {
  it('does not change the step before the mode or frequency is known', () => {
    tuning.driveAutoStep('', 14_200_000);
    expect(tuning.getTuningStep()).toBe(1_000);
    tuning.driveAutoStep('USB', 0);
    expect(tuning.getTuningStep()).toBe(1_000);
    tuning.driveAutoStep('', 0);
    expect(tuning.getTuningStep()).toBe(1_000);
  });

  it('setAutoStep(true) with no known receiver leaves the step untouched', () => {
    tuning.setTuningStep(1_000);
    tuning.setAutoStep(true);
    expect(tuning.isAutoStep()).toBe(true);
    expect(tuning.getTuningStep()).toBe(1_000);
  });

  it('setAutoStep(true) snaps the step to the active receiver pair', () => {
    setReceiver('CW', 14_200_000);
    tuning.setAutoStep(true);
    expect(tuning.getTuningStep()).toBe(100);
  });

  it('setAutoStep(true) reads the SUB receiver mode when SUB is active', () => {
    setReceiver('FM', 145_000_000, 'SUB');
    tuning.setAutoStep(true);
    expect(tuning.getTuningStep()).toBe(25_000);
  });
});

/**
 * MOR-2242 — the companion step sync PUT (`/api/local/v1/rc28/tuning-step`)
 * is a Pro-only supervisor endpoint that does not exist on a core-only
 * server. The browser logs a console error for every failed fetch
 * regardless of how page JS handles the response, so "degrade silently"
 * requires not firing the request at all: the PUT may only go out when the
 * local supervisor advertises itself through the
 * `<meta name="rigplane-local-supervisor">` marker it injects into the
 * served page.
 */
describe('tuning step store — companion PUT is supervisor-gated (MOR-2242)', () => {
  it('does not PUT the step to /api/local when no local supervisor advertises itself', () => {
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(500);
    expect(tuning.getTuningStep()).toBe(500);
    expect(fetchMock()).not.toHaveBeenCalled();
  });

  it('PUTs the step to the companion only when the supervisor meta tag is present', () => {
    advertiseSupervisor();
    setReceiver('USB', 14_200_000);
    tuning.setTuningStep(250);
    expect(fetchMock()).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock().mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('/api/local/v1/rc28/tuning-step');
    expect(init.method).toBe('PUT');
  });
});

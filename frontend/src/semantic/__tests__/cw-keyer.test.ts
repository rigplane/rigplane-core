/**
 * MOR-1262 decomposition slice 9A (MOR-1296) — `cwKeyer` optional fact group
 * (validator half). SAFETY-CRITICAL: break-in keys the transmitter.
 *
 * Facts only: break-in mode/delay, keyer speed, pitch, reverse paddle, APF,
 * TPF. See `radio-view-model.ts`'s `CwKeyerViewModel` doc comment for the
 * group-shape rationale (and for the three shipped `CwProps` fields
 * deliberately absent from it), and `radio-view-model-adapter.ts`'s
 * `deriveCwKeyer`/`deriveCwKeyerReasons` for the live derivation (covered by
 * the companion `cw-keyer-adapter.test.ts` and `cw-keyer-purity.isolated.test.ts`).
 *
 * Mirrors the companion families' (`rit-xit.test.ts`, `scan.test.ts`)
 * kill-tests, plus the one cross-field rule this family alone carried until
 * MOR-5396: a structurally-available `breakIn` under a `txPermit` that is not
 * `'allowed'`. The owner ruled on 2026-12-07 that the app does not limit
 * transmit — only the radio does — so the contract ties break-in to nothing
 * but its own reading; the block at the end pins that from both sides.
 */
import { describe, expect, it } from 'vitest';
import {
  validateRadioViewModel, type CwKeyerField, type CwKeyerViewModel,
} from '../radio-view-model';
import { topologyFixtures, withCwKeyer } from '../fixtures/topologies';

const AVAIL = { structural: true, operational: true } as const;
const OFF = { structural: false, operational: false } as const;
const base = topologyFixtures['1/single'];

describe('cwKeyer (MOR-1262 slice 9A)', () => {
  it('validates a cwKeyer-absent model and never adds the key', () => {
    expect(Object.keys(base)).not.toContain('cwKeyer');
    const validated = validateRadioViewModel(base);
    expect(Object.keys(validated)).not.toContain('cwKeyer');
    expect(validated.cwKeyer).toBeUndefined();
    expect(JSON.parse(JSON.stringify(validated))).toEqual(JSON.parse(JSON.stringify(base)));
  });

  it('validates a fully-populated cwKeyer group and returns it unchanged', () => {
    const withC = withCwKeyer(base);
    expect(validateRadioViewModel(withC).cwKeyer).toEqual(withC.cwKeyer);
  });

  it('rejects an explicit cwKeyer: null', () => {
    expect(() => validateRadioViewModel({ ...base, cwKeyer: null })).toThrow(TypeError);
  });

  it('rejects an explicit cwKeyer: {} — present, not absent, must satisfy its own shape', () => {
    expect(() => validateRadioViewModel({ ...base, cwKeyer: {} })).toThrow(TypeError);
  });

  it('rejects a non-numeric keyerSpeed reading value with a precise error path', () => {
    const withC = withCwKeyer(base);
    const malformed = {
      ...withC,
      cwKeyer: { ...withC.cwKeyer, keyerSpeed: { reading: { status: 'known', value: '24' }, availability: AVAIL } },
    };
    expect(() => validateRadioViewModel(malformed)).toThrow(/\$\.cwKeyer\.keyerSpeed\.reading\.value/);
  });

  it('rejects a non-boolean twinPeak reading value with a precise error path', () => {
    const withC = withCwKeyer(base);
    const malformed = {
      ...withC,
      cwKeyer: { ...withC.cwKeyer, twinPeak: { reading: { status: 'known', value: 1 }, availability: AVAIL } },
    };
    expect(() => validateRadioViewModel(malformed)).toThrow(/\$\.cwKeyer\.twinPeak\.reading\.value/);
  });

  it('rejects the RAW v2 int encoding for breakIn — the contract carries the tri-state, not 0/1/2', () => {
    const withC = withCwKeyer(base);
    const malformed = {
      ...withC,
      cwKeyer: { ...withC.cwKeyer, breakIn: { reading: { status: 'known', value: 1 }, availability: AVAIL } },
    };
    expect(() => validateRadioViewModel(malformed)).toThrow(/\$\.cwKeyer\.breakIn\.reading\.value/);
  });

  it('rejects a breakIn mode outside the closed union (no silent extra keyer mode)', () => {
    const withC = withCwKeyer(base);
    const malformed = {
      ...withC,
      cwKeyer: { ...withC.cwKeyer, breakIn: { reading: { status: 'known', value: 'qsk' }, availability: AVAIL } },
    };
    expect(() => validateRadioViewModel(malformed)).toThrow(/\$\.cwKeyer\.breakIn\.reading\.value/);
  });

  it.each(['off', 'semi', 'full'] as const)('accepts the %s break-in mode', (mode) => {
    const withC = withCwKeyer(base);
    const model = {
      ...withC,
      cwKeyer: { ...withC.cwKeyer, breakIn: { reading: { status: 'known', value: mode }, availability: AVAIL } },
    };
    expect(validateRadioViewModel(model).cwKeyer?.breakIn.reading).toEqual({ status: 'known', value: mode });
  });

  it('accepts an unknown reading distinct from a known one, independently per field', () => {
    const withC = withCwKeyer(base);
    const partial = {
      ...withC,
      cwKeyer: { ...withC.cwKeyer, apf: { reading: { status: 'unknown' }, availability: OFF } },
    };
    const validated = validateRadioViewModel(partial);
    expect(validated.cwKeyer?.apf).toEqual({ reading: { status: 'unknown' }, availability: OFF });
    expect(validated.cwKeyer?.pitchHz.reading).toEqual({ status: 'known', value: 600 });
  });

  it('rejects an unknown extra key inside cwKeyer', () => {
    const withC = withCwKeyer(base);
    expect(() => validateRadioViewModel({ ...base, cwKeyer: { ...withC.cwKeyer, bogus: 1 } })).toThrow(TypeError);
  });

  it('rejects an unknown extra key inside a single cwKeyer field', () => {
    const withC = withCwKeyer(base);
    const malformed = {
      ...withC,
      cwKeyer: {
        ...withC.cwKeyer,
        reversePaddle: { reading: { status: 'known', value: false }, availability: AVAIL, extra: true },
      },
    };
    expect(() => validateRadioViewModel(malformed)).toThrow(TypeError);
  });

  it('rejects a reading that carries a value key while unknown', () => {
    const withC = withCwKeyer(base);
    const malformed = {
      ...withC,
      cwKeyer: { ...withC.cwKeyer, breakIn: { reading: { status: 'unknown', value: 'full' }, availability: AVAIL } },
    };
    expect(() => validateRadioViewModel(malformed)).toThrow(TypeError);
  });

  it('rejects a cwKeyer group missing a key (no partial 9A shape survives)', () => {
    const withC = withCwKeyer(base);
    const { apf: _apf, ...withoutApf } = withC.cwKeyer as CwKeyerViewModel;
    expect(() => validateRadioViewModel({ ...withC, cwKeyer: withoutApf })).toThrow(TypeError);
  });

  it('every field of a fully-populated group round-trips its own value', () => {
    const validated = validateRadioViewModel(withCwKeyer(base)).cwKeyer as CwKeyerViewModel;
    const knownValue = <T>(f: CwKeyerField<T>): T | undefined =>
      f.reading.status === 'known' ? f.reading.value : undefined;
    expect(knownValue(validated.breakIn)).toBe('semi');
    expect(knownValue(validated.breakInDelay)).toBe(64);
    expect(knownValue(validated.keyerSpeed)).toBe(24);
    expect(knownValue(validated.pitchHz)).toBe(600);
    expect(knownValue(validated.reversePaddle)).toBe(false);
    expect(knownValue(validated.apf)).toBe(0);
    expect(knownValue(validated.twinPeak)).toBe(false);
  });
});

/**
 * MOR-1682: the group optionally carries the profile-declared pitch display
 * domain (`controls.cw_pitch`'s `{min, max, step, origin}`) — one control,
 * one domain, sitting on the group beside the field it governs. Absent means
 * the radio declared nothing usable; the group states the domain, never a
 * fallback. Same `{min, max, step, origin}` shape the NR-level projection
 * already validates.
 */
describe('cwKeyer.pitchDomain (MOR-1682)', () => {
  const FTX1 = { min: 300, max: 1050, step: 10, origin: 300 } as const;

  it('accepts a profile-declared pitchDomain and round-trips it unchanged', () => {
    const withC = withCwKeyer(base);
    const model = { ...withC, cwKeyer: { ...withC.cwKeyer, pitchDomain: FTX1 } };
    const validated = validateRadioViewModel(model).cwKeyer as CwKeyerViewModel;
    expect(validated.pitchDomain).toEqual({ min: 300, max: 1050, step: 10, origin: 300 });
    expect(validated).toEqual(model.cwKeyer);
  });

  it('still validates without pitchDomain — absence is the no-usable-domain state', () => {
    const withC = withCwKeyer(base);
    expect(Object.keys(withC.cwKeyer as CwKeyerViewModel)).not.toContain('pitchDomain');
    const validated = validateRadioViewModel(withC).cwKeyer as CwKeyerViewModel;
    expect(validated.pitchDomain).toBeUndefined();
  });

  it.each([
    ['a string in place of the group', '300..1050'],
    ['a domain missing origin', { min: 300, max: 1050, step: 10 }],
    ['a non-numeric bound', { min: '300', max: 1050, step: 10, origin: 300 }],
    ['an extra key beyond the four domain keys', { min: 300, max: 1050, step: 10, origin: 300, unit: 'Hz' }],
  ])('rejects %s', (_label, pitchDomain) => {
    const withC = withCwKeyer(base);
    const malformed = { ...withC, cwKeyer: { ...withC.cwKeyer, pitchDomain } };
    expect(() => validateRadioViewModel(malformed)).toThrow(/\$\.cwKeyer\.pitchDomain/);
  });
});

/**
 * MOR-2475 F1: the key-speed domain gets exactly the `pitchDomain`
 * treatment — an optional `{min, max, step, origin}` group fact stating the
 * profile-declared `controls.key_speed` display domain, absent when the
 * radio declares nothing usable.
 */
describe('cwKeyer.keySpeedDomain (MOR-2475 F1)', () => {
  const X6100 = { min: 5, max: 50, step: 1, origin: 5 } as const;

  it('accepts a profile-declared keySpeedDomain and round-trips it unchanged', () => {
    const withC = withCwKeyer(base);
    const model = { ...withC, cwKeyer: { ...withC.cwKeyer, keySpeedDomain: X6100 } };
    const validated = validateRadioViewModel(model).cwKeyer as CwKeyerViewModel;
    expect(validated.keySpeedDomain).toEqual({ min: 5, max: 50, step: 1, origin: 5 });
    expect(validated).toEqual(model.cwKeyer);
  });

  it('still validates without keySpeedDomain — absence is the no-usable-domain state', () => {
    const withC = withCwKeyer(base);
    expect(Object.keys(withC.cwKeyer as CwKeyerViewModel)).not.toContain('keySpeedDomain');
    const validated = validateRadioViewModel(withC).cwKeyer as CwKeyerViewModel;
    expect(validated.keySpeedDomain).toBeUndefined();
  });

  it.each([
    ['a string in place of the group', '5..50'],
    ['a domain missing origin', { min: 5, max: 50, step: 1 }],
    ['a non-numeric bound', { min: '5', max: 50, step: 1, origin: 5 }],
    ['an extra key beyond the four domain keys', { min: 5, max: 50, step: 1, origin: 5, unit: 'WPM' }],
  ])('rejects %s', (_label, keySpeedDomain) => {
    const withC = withCwKeyer(base);
    const malformed = { ...withC, cwKeyer: { ...withC.cwKeyer, keySpeedDomain } };
    expect(() => validateRadioViewModel(malformed)).toThrow(/\$\.cwKeyer\.keySpeedDomain/);
  });
});

/**
 * MOR-5396 — break-in is an ORDINARY SETTING in the contract too: a
 * structurally-available `breakIn` is tied to nothing but its own reading.
 * Until 2026-12-07 `validateRadioViewModel` REJECTED such a model under any
 * non-`'allowed'` `txPermit` that carried no `cwKeyer.breakIn` disabled
 * reason (MOR-1296's fail-closed half, "safety constraint 2/3"). The owner
 * ruled that the app does not limit transmit — only the radio does — so the
 * static band table is information and never disables the setting.
 * "No second permit" is unchanged: `txPermit` stays the ONE model-level fact
 * and the CW path still re-derives none of it.
 */
describe('cwKeyer break-in is an ordinary setting — the contract carries no txPermit clause (MOR-5396)', () => {
  const armed = withCwKeyer(base);
  const unobservedTarget = {
    ...armed,
    txTarget: { status: 'unknown' as const, reason: 'not-observed' as const },
    vfos: armed.vfos.map((vfo) => ({ ...vfo, isTxTarget: false })),
  };

  // Kills: the old clause coming back for any ONE status. Each non-allowed
  // permit validates with NO disabled reason, and the reading survives.
  it.each([
    ['denied', { status: 'denied', reason: 'outside-configured-ranges' }],
    ['unknown (ranges unconfigured)', { status: 'unknown', reason: 'ranges-unconfigured' }],
    ['unknown (tx target unknown)', { status: 'unknown', reason: 'tx-target-unknown' }],
  ] as const)(
    'accepts a structurally-available, positively read breakIn under a %s txPermit with no cwKeyer.breakIn reason',
    (_label, txPermit) => {
      const model = { ...unobservedTarget, txPermit, disabledReasons: [] };
      expect(() => validateRadioViewModel(model)).not.toThrow();
      expect(validateRadioViewModel(model).cwKeyer?.breakIn.reading)
        .toEqual({ status: 'known', value: 'semi' });
    },
  );

  it('needs no reason when txPermit is positively allowed', () => {
    expect(base.txPermit.status).toBe('allowed');
    expect(() => validateRadioViewModel(armed)).not.toThrow();
    expect(armed.disabledReasons).toEqual([]);
  });

  it('needs no reason when break-in is structurally absent — nothing to key with', () => {
    const model = {
      ...unobservedTarget,
      txPermit: { status: 'unknown', reason: 'tx-target-unknown' },
      disabledReasons: [],
      cwKeyer: { ...armed.cwKeyer, breakIn: { reading: { status: 'unknown' }, availability: OFF } },
    };
    expect(() => validateRadioViewModel(model)).not.toThrow();
  });

  // An unread break-in is still an honest reading the contract accepts as
  // `unknown`; the SURFACE keeps that control disabled (`usable()` in
  // `CwKeyerSurface.svelte`, pinned there). The contract's own job is only to
  // refuse a fabricated value, never to tie the field to the permit.
  it('accepts an UNKNOWN break-in reading as its own honest shape', () => {
    const model = {
      ...unobservedTarget,
      txPermit: { status: 'unknown', reason: 'tx-target-unknown' },
      disabledReasons: [],
      cwKeyer: {
        ...armed.cwKeyer,
        breakIn: { reading: { status: 'unknown' }, availability: { structural: true, operational: false } },
      },
    };
    expect(validateRadioViewModel(model).cwKeyer?.breakIn.reading).toEqual({ status: 'unknown' });
  });
});

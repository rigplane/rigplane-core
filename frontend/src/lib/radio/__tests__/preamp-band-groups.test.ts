import { describe, expect, it } from 'vitest';
import { preampChoicesFor } from '../preamp-band-groups';
import type { Capabilities } from '../../types/capabilities';

// rigs/ftx1.toml [[preamp.band_groups]] as the server publishes it
// (`preBandGroups`), beside the radio-wide `preValues`/`preLabels`.
const HF = { values: [0, 1, 2], labels: { '0': 'IPO', '1': 'AMP1', '2': 'AMP2' } };
const ON_OFF = { values: [0, 1], labels: { '0': 'OFF', '1': 'ON' } };

const ftx1 = {
  preValues: [0, 1, 2],
  preLabels: { '0': 'IPO', '1': 'AMP1', '2': 'AMP2' },
  preBandGroups: [
    { group: 0, minHz: 0, maxHz: 88_000_000, ...HF },
    { group: 1, minHz: 88_000_000, maxHz: 400_000_000, ...ON_OFF },
    { group: 2, minHz: 400_000_000, maxHz: 470_000_000, ...ON_OFF },
  ],
} as unknown as Capabilities;

describe('preampChoicesFor', () => {
  it('offers IPO/AMP1/AMP2 on HF and 6 m, and only OFF/ON on VHF and UHF', () => {
    expect(preampChoicesFor(ftx1, 14_074_000)).toEqual(HF);
    expect(preampChoicesFor(ftx1, 50_125_000)).toEqual(HF);
    expect(preampChoicesFor(ftx1, 144_500_000)).toEqual(ON_OFF);
    expect(preampChoicesFor(ftx1, 444_000_000)).toEqual(ON_OFF);
  });

  it('reads the range as [minHz, maxHz)', () => {
    expect(preampChoicesFor(ftx1, 88_000_000)).toEqual(ON_OFF);
    expect(preampChoicesFor(ftx1, 400_000_000)).toEqual(ON_OFF);
    expect(preampChoicesFor(ftx1, 470_000_000)).toEqual({
      values: [0, 1, 2],
      labels: { '0': 'IPO', '1': 'AMP1', '2': 'AMP2' },
    });
  });

  it('follows a band change from the same capabilities, with no reload', () => {
    // The capabilities are fetched once per session; only the live state
    // (the tuned frequency) moves, and that alone must move the steps.
    expect(preampChoicesFor(ftx1, 14_074_000).values).toEqual([0, 1, 2]);
    expect(preampChoicesFor(ftx1, 444_000_000).values).toEqual([0, 1]);
    expect(preampChoicesFor(ftx1, 14_074_000).values).toEqual([0, 1, 2]);
  });

  it('keeps the radio-wide domain while no frequency is known', () => {
    const radioWide = { values: [0, 1, 2], labels: { '0': 'IPO', '1': 'AMP1', '2': 'AMP2' } };
    expect(preampChoicesFor(ftx1, null)).toEqual(radioWide);
    expect(preampChoicesFor(ftx1, undefined)).toEqual(radioWide);
  });

  it('keeps the radio-wide domain on a radio without band groups', () => {
    const plain = {
      preValues: [0, 1],
      preLabels: { '0': 'OFF', '1': 'ON' },
    } as unknown as Capabilities;
    expect(preampChoicesFor(plain, 444_000_000)).toEqual({ values: [0, 1], labels: { '0': 'OFF', '1': 'ON' } });
    const unlabelled = { preValues: [0, 1] } as unknown as Capabilities;
    expect(preampChoicesFor(unlabelled, 14_074_000)).toEqual({ values: [0, 1], labels: {} });
  });

  it('never invents a catalog without one', () => {
    expect(preampChoicesFor(null, 14_074_000)).toEqual({ values: [], labels: {} });
    expect(preampChoicesFor(undefined, undefined)).toEqual({ values: [], labels: {} });
  });

  it('ignores a malformed band-group table and keeps the radio-wide domain', () => {
    const notAList = { ...ftx1, preBandGroups: 'nope' } as unknown as Capabilities;
    const badBounds = {
      ...ftx1,
      preBandGroups: [{ group: 2, minHz: 'low', maxHz: 470_000_000, ...ON_OFF }],
    } as unknown as Capabilities;
    const radioWide = { values: ftx1.preValues, labels: ftx1.preLabels };
    expect(preampChoicesFor(notAList, 444_000_000)).toEqual(radioWide);
    expect(preampChoicesFor(badBounds, 444_000_000)).toEqual(radioWide);
  });
});

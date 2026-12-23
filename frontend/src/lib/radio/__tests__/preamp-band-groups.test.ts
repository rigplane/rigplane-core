import { describe, expect, it } from 'vitest';
import { preampChoicesFor } from '../preamp-band-groups';
import { validateCapabilities } from '../../types/capabilities';

const parse = (fields: object) => validateCapabilities({ model: 'fixture', scope: false, audio: false, tx: false, capabilities: [], receivers: 1, vfoScheme: 'ab', freqRanges: [], modes: [], filters: [], audioConfig: { sampleRate: 48_000, channels: 1, codecs: ['pcm'] }, webrtc: { available: false, enabled: false }, txBands: null, ...fields });

// rigs/ftx1.toml [[preamp.band_groups]] as the server publishes it
// (`preBandGroups`), beside the radio-wide `preValues`/`preLabels`.
const HF = { values: [0, 1, 2], labels: { '0': 'IPO', '1': 'AMP1', '2': 'AMP2' } };
const ON_OFF = { values: [0, 1], labels: { '0': 'OFF', '1': 'ON' } };

const ftx1 = parse({
  preValues: [0, 1, 2],
  preLabels: { '0': 'IPO', '1': 'AMP1', '2': 'AMP2' },
  preBandGroups: [
    { group: 0, minHz: 0, maxHz: 88_000_000, ...HF },
    { group: 1, minHz: 88_000_000, maxHz: 400_000_000, ...ON_OFF },
    { group: 2, minHz: 400_000_000, maxHz: 470_000_001, ...ON_OFF },
  ],
});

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
    expect(preampChoicesFor(ftx1, 470_000_000)).toEqual(ON_OFF);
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
    const plain = parse({
      preValues: [0, 1],
      preLabels: { '0': 'OFF', '1': 'ON' },
    });
    expect(preampChoicesFor(plain, 444_000_000)).toEqual({ values: [0, 1], labels: { '0': 'OFF', '1': 'ON' } });
    const unlabelled = parse({ preValues: [0, 1] });
    expect(preampChoicesFor(unlabelled, 14_074_000)).toEqual({ values: [0, 1], labels: {} });
  });

  it('never invents a catalog without one', () => {
    expect(preampChoicesFor(null, 14_074_000)).toEqual({ values: [], labels: {} });
    expect(preampChoicesFor(undefined, undefined)).toEqual({ values: [], labels: {} });
  });

  it('rejects malformed band groups at the wire boundary', () => {
    expect(() => parse({ ...ftx1, preBandGroups: 'nope' })).toThrow();
    expect(() => parse({ ...ftx1, preBandGroups: [{ group: 2, minHz: 'low', maxHz: 470_000_001, ...ON_OFF }] })).toThrow();
  });
});

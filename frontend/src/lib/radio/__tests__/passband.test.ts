import { describe, expect, it } from 'vitest';
import { getPassbandEdgesHz, type PassbandShift } from '../passband';

const none = { kind: 'none' } as const;
const twin = (innerHz: number, outerHz: number): PassbandShift => ({ kind: 'twin-pbt', innerHz, outerHz });

describe('getPassbandEdgesHz', () => {
  it.each([
    ['IC-7300', 'USB', 300, 2700], ['IC-7300', 'LSB', -2700, -300],
    ['IC-7300', 'CW', -1200, 1200], ['IC-7300', 'CW-R', -1200, 1200],
    ['IC-7300', 'RTTY', -1200, 1200], ['IC-7300', 'RTTY-R', -1200, 1200],
    ['FTX-1', 'CW-U', -1200, 1200], ['FTX-1', 'CW-L', -1200, 1200],
    ['FTX-1', 'RTTY-U', -1200, 1200], ['FTX-1', 'RTTY-L', -1200, 1200],
    ['FTX-1', 'DATA-L', -2700, -300], ['FTX-1', 'DATA-U', 300, 2700],
    ['FTX-1', 'FM-N', -1200, 1200], ['FTX-1', 'DATA-FM-N', -1200, 1200],
    ['FTX-1', 'AM-N', -1200, 1200], ['FTX-1', 'WFM', -1200, 1200],
    ['FTX-1', 'C4FM-DN', -1200, 1200], ['FTX-1', 'C4FM-VW', -1200, 1200],
    ['FT-991A', 'C4FM', -1200, 1200], ['RSPdx', 'NFM', -1200, 1200],
    ['G7250', 'usb', 300, 2700], ['G7250', 'AM', -1200, 1200],
    ['G7250', 'FM', -1200, 1200], ['IC-705', 'DV', -1200, 1200],
    ['IC-7610', 'PSK-R', 0, 2400], ['TX-500', 'DIG', 0, 2400],
  ] as const)('places %s %s', (radio, mode, lowHz, highHz) => {
    const shift: PassbandShift = radio === 'IC-7300' ? twin(0, 0)
      : radio === 'FTX-1' ? { kind: 'if-shift', hz: 0 } : none;
    expect(getPassbandEdgesHz(mode, 2400, shift)).toMatchObject({ lowHz, highHz, position: 'convention' });
  });

  it.each([
    ['USB', 300, 600, 3000], ['USB', -300, 0, 2400],
    ['LSB', 300, -3000, -600], ['LSB', -300, -2400, 0],
    ['DATA-L', 300, -3000, -600], ['DATA-U', 300, 600, 3000],
    ['CW-L', 300, -1500, 900],
    ['CW-U', 300, -900, 1500], ['RTTY-L', 300, -1500, 900],
    ['RTTY-U', 300, -900, 1500], ['CW-R', 300, -900, 1500],
    ['RTTY-R', 300, -900, 1500],
  ] as const)('maps %s audio shift %d Hz to RF', (mode, hz, lowHz, highHz) => {
    expect(getPassbandEdgesHz(mode, 2400, { kind: 'if-shift', hz })).toMatchObject({ lowHz, highHz, legs: null });
    expect(getPassbandEdgesHz(mode, 2400, twin(hz, hz))).toMatchObject({
      lowHz, highHz, legs: [{ lowHz, highHz }, { lowHz, highHz }],
    });
  });

  it('returns the overlap and both legs in inner/outer order', () => {
    const inner = { lowHz: 600, highHz: 3000 };
    const outer = { lowHz: 100, highHz: 2500 };
    expect(getPassbandEdgesHz('USB', 2400, twin(300, -200))).toEqual({
      lowHz: 600, highHz: 2500, legs: [inner, outer], position: 'convention',
    });
    expect(getPassbandEdgesHz('USB', 2400, twin(-200, 300))).toMatchObject({
      lowHz: 600, highHz: 2500, legs: [outer, inner],
    });
  });

  it('clips a 3600 Hz passband at the carrier and mirrors it on LSB', () => {
    expect(getPassbandEdgesHz('USB', 3600, none)).toMatchObject({ lowHz: 0, highHz: 3300 });
    expect(getPassbandEdgesHz('LSB', 3600, none)).toMatchObject({ lowHz: -3300, highHz: 0 });
  });

  it('clips the individual LSB windows before intersecting them', () => {
    expect(getPassbandEdgesHz('LSB', 3600, twin(400, -200))).toMatchObject({
      lowHz: -3100, highHz: -100, legs: [{ lowHz: -3700, highHz: -100 }, { lowHz: -3100, highHz: 0 }],
    });
  });

  it('keeps a fully shifted-out USB window empty at the carrier', () => {
    expect(getPassbandEdgesHz('USB', 500, { kind: 'if-shift', hz: -1800 }))
      .toMatchObject({ lowHz: 0, highHz: 0 });
  });

  it('has an empty overlap at opposite limits of the 500 Hz PBT lattice', () => {
    expect(getPassbandEdgesHz('USB', 500, twin(-250, 250))).toMatchObject({ lowHz: 1500, highHz: 1500 });
  });

  it.each([0, -10, Infinity, NaN, null])('rejects width %s', (width) => {
    expect(getPassbandEdgesHz('USB', width, none)).toBeNull();
  });

  it('rejects missing mode and unusable shift facts', () => {
    expect(getPassbandEdgesHz(null, 2400, none)).toBeNull();
    expect(getPassbandEdgesHz(' ', 2400, none)).toBeNull();
    expect(getPassbandEdgesHz('USB', 2400, twin(0, NaN))).toBeNull();
    expect(getPassbandEdgesHz('USB', 2400, { kind: 'if-shift', hz: Infinity })).toBeNull();
  });
});

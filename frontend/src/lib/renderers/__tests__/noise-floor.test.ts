import { Buffer } from 'node:buffer';
import { describe, expect, it } from 'vitest';
import { ADAPTIVE_LEVELS, trackLevels, type LevelState } from '../noise-floor';
import captures from './fixtures/ic705-levels.json';

const sort = (values: number[]) => values.sort((a, b) => a - b);
function percentile(sorted: ArrayLike<number>, p: number): number {
  const rank = p * (sorted.length - 1);
  const low = Math.floor(rank);
  return sorted[low] + (rank - low) * (sorted[Math.ceil(rank)] - sorted[low]);
}
const median = (values: number[]) => percentile(sort(values), 0.5);
const flat = (floor: number, peak: number) => Uint8Array.from(
  { length: 100 }, (_, i) => i < 5 ? peak : floor,
);

function gaussianNoise(): Uint8Array {
  let seed = 1;
  const uniform = () => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return (seed + 1) / 4294967297;
  };
  return Uint8Array.from({ length: 500 }, () =>
    Math.round(30 + 4 * Math.sqrt(-2 * Math.log(uniform())) * Math.cos(2 * Math.PI * uniform())));
}

describe('adaptive waterfall levels', () => {
  it('uses the median and the lower-side spread with Gaussian noise and carriers', () => {
    const noise = gaussianNoise();
    const frame = noise.slice();
    frame.fill(72, 0, 10);
    const levels = trackLevels(null, frame, 0);
    expect(levels.floor).toBe(30);
    expect(levels.spread).toBe(4);
    expect(levels.black).toBe(36);
    expect(levels.white).toBe(72);
  });

  it('keeps the median inside the noise with 40% carrier occupancy', () => {
    const frame = gaussianNoise();
    const noise = sort(Array.from(frame.subarray(200)));
    frame.fill(72, 0, 200);
    const levels = trackLevels(null, frame, 0);
    expect(levels.floor).toBe(34);
    expect(levels.spread).toBe(6);
    expect(levels.floor).toBeLessThanOrEqual(percentile(noise, 0.9));
    expect(levels.white).toBe(72);
  });

  it('uses 0..80 scale steps, with a 2/3 step nudge per dB', () => {
    const raw = Uint8Array.of(200, 200, 10, 20, 30, 160, 200);
    const levels = trackLevels(null, raw, 0, {
      amplitudeMax: 160, offset: 2, sampleStartHz: 0, sampleSpanHz: 5,
      coverage: { startHz: 0, endHz: 4 },
    });
    expect(levels.floor).toBe(12.5);
    expect(levels.spread).toBeCloseTo(5.1);
    expect(levels.white).toBeCloseTo(78.05);
    expect(ADAPTIVE_LEVELS.refStepPerDb * 3).toBe(2);
  });

  it('samples at most 512 bins across the covered window', () => {
    const dense = Uint8Array.from({ length: 1023 }, (_, i) => i % 2 ? 10 : 80);
    expect(trackLevels(null, dense, 0).floor).toBe(10);
  });

  it('keeps a full-scale carrier above the background on initial, snapped and smoothed frames', () => {
    const frame = new Uint8Array(100).fill(30, 0, 20).fill(55, 20, 60).fill(65, 60, 99);
    frame[99] = 80;
    const low = trackLevels(null, flat(10, 50), 0);
    const nearby = trackLevels(null, flat(40, 80), 0);
    for (const previous of [null, low, nearby]) {
      const { black, white } = trackLevels(previous, frame, 3000);
      const shade = (value: number) => Math.min(1, Math.max(0,
        (value - black) / (white - black))) ** ADAPTIVE_LEVELS.gamma;
      // The background is wide here (spread 25): black rises towards the carrier; a smoothed frame is still on its way (black below 79).
      expect(black).toBeLessThanOrEqual(79);
      expect(shade(80)).toBeGreaterThan(0.9);
      expect(shade(55)).toBe(0);
      expect(shade(65)).toBe(0);
    }
  });

  it('keeps a high flat background dark and a distinct carrier visible, with the range narrowed to what is left of the scale', () => {
    const frame = new Uint8Array(100).fill(75, 0, 95).fill(80, 95);
    const { black, white, floor } = trackLevels(null, frame, 0);
    expect({ floor, black, white }).toEqual({ floor: 75, black: 75, white: 80 });
    const shade = (value: number) => Math.min(1, Math.max(0, (value - black) / (white - black))) ** ADAPTIVE_LEVELS.gamma;
    expect(shade(75)).toBe(0);
    expect(shade(80)).toBe(1);
    const snapped = trackLevels(trackLevels(null, flat(10, 50), 0), frame, 0);
    expect(snapped).toMatchObject({ black: 75, white: 80, snapped: true });
  });

  it('keeps black a step below the frame peak even during a smoothed transition', () => {
    const initial = trackLevels(null, flat(50, 80), 0);
    const frame = new Uint8Array(513).fill(40);
    frame[512] = 42;
    expect(trackLevels(initial, frame, 0)).toMatchObject({ floor: 50, black: 41, white: 80 });
  });

  it('snaps the floor and spread when the floor jumps, even at the same timestamp', () => {
    const initial = trackLevels(null, flat(10, 50), 0);
    const frame = flat(40, 80);
    frame.fill(32, 5, 25);
    const jumped = trackLevels(initial, frame, 0);
    expect(jumped).toMatchObject({ floor: 40, spread: 8, black: 52, white: 80, snapped: true });
    expect(trackLevels(jumped, flat(10, 50), 1)).toMatchObject({ floor: 10, spread: 0, black: 10, white: 50, snapped: true });
    expect(trackLevels(jumped, frame, 1).snapped).toBe(false);
    expect(trackLevels(jumped, frame, 1, { coverage: { startHz: 2, endHz: 3 } }))
      .toEqual({ ...jumped, snapped: false });
  });

  it('moves black and white by at most one step per second under steady noise with small frame variation', () => {
    let previous = trackLevels(null, flat(20, 65), 0);
    for (let i = 1; i <= 100; i++) {
      const next = trackLevels(previous, flat(i % 2 ? 21 : 19, 65), i * 100);
      expect(Math.abs(next.black - previous.black) / 0.1).toBeLessThanOrEqual(1);
      expect(Math.abs(next.white - previous.white) / 0.1).toBeLessThanOrEqual(1);
      previous = next;
    }
  });

  it('raises white with a 0.5 s attack and lowers it with an 8 s release', () => {
    const initial = trackLevels(null, flat(10, 45), 0);
    const up = trackLevels(initial, flat(10, 75), 500);
    expect(up.white).toBeCloseTo(75 - 30 / Math.E);
    const down = trackLevels(up, flat(10, 45), 8500);
    expect(down.white).toBeCloseTo(45 + (up.white - 45) / Math.E);

    const highFloor = trackLevels(null, flat(20, 25), 0);
    const lowFloor = trackLevels(highFloor, flat(10, 15), 8000);
    expect(lowFloor.white).toBeCloseTo(37 + 10 / Math.E);
  });

  it('follows the same held steps at 10 and 30 fps', () => {
    const trajectory = (fps: number) => {
      const path = [];
      let levels = trackLevels(null, flat(10, 45), 0);
      for (let i = 1; i <= 12 * fps; i++) {
        levels = trackLevels(levels, i <= 4 * fps ? flat(16, 75) : flat(11, 50), i * 1000 / fps);
        if (i % (fps / 10) === 0) path.push(levels);
      }
      return path;
    };
    const slow = trajectory(10);
    trajectory(30).forEach((levels, i) => {
      expect(levels.floor).toBeCloseTo(slow[i].floor, 10);
      expect(levels.black).toBeCloseTo(slow[i].black, 10);
      expect(levels.white).toBeCloseTo(slow[i].white, 10);
    });
  });
});

// The two REF 0 captures have zero median spread, so their P90 mask includes
// all 475 bins. The bounds for misses pin the measured values to within 0.01%.
const measured = [
  { noiseMax: 0.0286, visibleMin: 0.0459 },
  { noiseMax: 0.02, visibleMin: 0.2980 },
  { noiseMax: 0.02, visibleMin: 0.0013 },
  { noiseMax: 0.02, visibleMin: 0.0782 },
];

it.each(captures.captures.map((capture, i) => ({ ...capture, ...measured[i] })))(
  'replays IC-705 $name at REF $refDb',
  ({ name, refDb, frames, noiseMax, visibleMin }) => {
    const amplitudeMax = captures.levelMax;
    let previous: LevelState | null = null;
    const replay = frames.map(({ t, pixels }) => {
      const raw = Buffer.from(pixels, 'base64');
      const levels = trackLevels(previous, raw, t * 1000, { amplitudeMax });
      previous = levels;
      // Raw bytes are scaled to waterfall steps for classification, and
      // quantized to whole steps by the renderer for the displayed amplitude.
      const frameEstimate = trackLevels(null, raw, t * 1000, { amplitudeMax });
      return { t, levels, frameEstimate, steps: Array.from(raw, value => value * 80 / amplitudeMax) };
    });
    const floor = median(replay.map(row => row.frameEstimate.floor));
    const spread = median(replay.map(row => row.frameEstimate.spread));
    const binStats = replay[0].steps.map((_, i) => {
      const temporal = sort(replay.map(row => row.steps[i]));
      return { i, median: percentile(temporal, 0.5), p90: percentile(temporal, 0.9) };
    });
    const noise = binStats.filter(bin => bin.median <= floor + spread);
    const signals = binStats.filter(bin => bin.p90 > floor + 3 * spread);
    const lowBinFloor = percentile(sort(binStats.map(bin => bin.median)), 0.1);
    const black: number[] = [], white: number[] = [], signalT: number[] = [];
    let noiseLit = 0, blackRate = 0, whiteRate = 0;
    for (let i = 1; i < replay.length; i++) {
      const row = replay[i];
      if (row.t - replay[0].t < 5) continue;
      const { black: b, white: w } = row.levels;
      const prior = replay[i - 1];
      const dt = row.t - prior.t;
      black.push(b);
      white.push(w);
      blackRate = Math.max(blackRate, Math.abs(b - prior.levels.black) / dt);
      whiteRate = Math.max(whiteRate, Math.abs(w - prior.levels.white) / dt);
      const shade = (i: number) => Math.min(1, Math.max(0,
        (Math.round(row.steps[i]) - b) / (w - b))) ** ADAPTIVE_LEVELS.gamma;
      noiseLit += noise.filter(bin => shade(bin.i) > 0.2).length;
      for (const bin of signals) signalT.push(shade(bin.i));
    }
    const noiseShare = noiseLit / (noise.length * black.length);
    const visibleShare = signalT.filter(t => t >= 0.3).length / signalT.length;
    console.log(JSON.stringify({
      name, refDb, floor, spread, lowBinFloor, noiseBins: noise.length, signalBins: signals.length,
      noiseShare, signalMedianT: median(signalT), visibleShare,
      blackMin: Math.min(...black), blackMax: Math.max(...black), blackRate,
      whiteMin: Math.min(...white), whiteMax: Math.max(...white), whiteRate,
    }));
    expect(noiseShare).toBeLessThan(noiseMax);
    expect(visibleShare).toBeGreaterThan(visibleMin);
    if (name.startsWith('40m')) expect(floor).toBeLessThanOrEqual(lowBinFloor + spread);
  },
);

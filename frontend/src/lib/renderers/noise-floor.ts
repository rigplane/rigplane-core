import type { View } from '../runtime/scope-view';

const MAX_SAMPLES = 512;

// Levels, spread, minRange and snap are steps on the normalized 0..80 scale
// (raw * 80 / amplitudeMax). REF is a manual nudge of 2/3 step per dB.
export const ADAPTIVE_LEVELS = {
  spreadMultiplier: 1.5,
  minRange: 27,
  snap: 24,
  noiseTauMs: 3000,
  attackTauMs: 500,
  releaseTauMs: 8000,
  gamma: 0.85,
  refStepPerDb: 40 / 60,
  traceFloorHeight: 0.16,
} as const;

export interface LevelState {
  readonly timestampMs: number;
  readonly floor: number;
  readonly spread: number;
  readonly whiteEstimate: number;
  readonly black: number;
  readonly white: number;
  readonly snapped: boolean;
}

interface LevelFrame {
  amplitudeMax?: number;
  offset?: number;
  sampleStartHz?: number;
  sampleSpanHz?: number;
  coverage?: View;
}

function percentile(sorted: number[], p: number): number {
  const i = (sorted.length - 1) * p;
  const lower = Math.floor(i);
  return sorted[lower] + (sorted[Math.ceil(i)] - sorted[lower]) * (i - lower);
}

function follow(current: number, target: number, elapsedMs: number, tauMs: number): number {
  return current + (target - current) * -Math.expm1(-elapsedMs / tauMs);
}

export function trackLevels(
  previous: LevelState | null, data: Uint8Array, timestampMs: number,
  { amplitudeMax = 80, offset = 0, sampleStartHz = 0, sampleSpanHz = 1, coverage }: LevelFrame = {},
): LevelState {
  const count = data.length - offset;
  let first = 0, end = count;
  if (coverage) {
    const startBin = (coverage.startHz - sampleStartHz) * count / sampleSpanHz;
    const endBin = (coverage.endHz - sampleStartHz) * count / sampleSpanHz;
    first = Math.max(0, Math.ceil(Math.min(startBin, endBin) - 0.5));
    end = Math.min(count, Math.ceil(Math.max(startBin, endBin) - 0.5));
  }

  const length = end - first;
  const size = Math.min(MAX_SAMPLES, length);
  const samples: number[] = [];
  for (let i = 0; i < size; i++) {
    const raw = data[offset + first + Math.floor(i * length / size)];
    samples.push(Math.min(raw, amplitudeMax) * 80 / amplitudeMax);
  }
  if (samples.length === 0) {
    return previous ? { ...previous, snapped: false } : { timestampMs, floor: 0, spread: 0, black: 0,
      whiteEstimate: ADAPTIVE_LEVELS.minRange, white: ADAPTIVE_LEVELS.minRange, snapped: false };
  }
  samples.sort((a, b) => a - b);

  const median = percentile(samples, 0.5);
  const lowerSpread = median - percentile(samples, 0.16);
  const { snap, noiseTauMs, spreadMultiplier, minRange, attackTauMs, releaseTauMs } = ADAPTIVE_LEVELS;
  let frameMax = samples[samples.length - 1];
  if (size < length) {
    let rawMax = 0;
    for (let i = first; i < end; i++) rawMax = Math.max(rawMax, data[offset + i]);
    frameMax = Math.min(rawMax, amplitudeMax) * 80 / amplitudeMax;
  }
  // One scale step leaves room for peak rounding in the waterfall shader; the
  // black point never needs to go higher than that, however flat the background.
  const maxBlack = Math.max(0, frameMax - 1);
  // The range above black is `minRange` steps, or what is left of the 0..80 scale (at least one step).
  const whiteAbove = (black: number): number => black + Math.max(1, Math.min(minRange, 80 - black));
  const estimatedBlack = Math.min(median + spreadMultiplier * lowerSpread, maxBlack);
  const targetWhite = Math.max(percentile(samples, 0.99), whiteAbove(estimatedBlack));
  timestampMs = Math.max(previous?.timestampMs ?? timestampMs, timestampMs);
  if (previous === null || Math.abs(previous.floor - median) > snap) {
    return { timestampMs, floor: median, spread: lowerSpread, black: estimatedBlack,
      whiteEstimate: targetWhite, white: targetWhite, snapped: previous !== null };
  }
  const elapsedMs = timestampMs - previous.timestampMs;
  const floor = follow(previous.floor, median, elapsedMs, noiseTauMs);
  const spread = follow(previous.spread, lowerSpread, elapsedMs, noiseTauMs);
  const black = Math.min(floor + spreadMultiplier * spread, maxBlack);
  const whiteTauMs = targetWhite > previous.whiteEstimate ? attackTauMs : releaseTauMs;
  const whiteEstimate = follow(previous.whiteEstimate, targetWhite, elapsedMs, whiteTauMs);
  return { timestampMs, floor, spread, whiteEstimate, black,
    white: Math.max(whiteEstimate, whiteAbove(black)), snapped: false };
}

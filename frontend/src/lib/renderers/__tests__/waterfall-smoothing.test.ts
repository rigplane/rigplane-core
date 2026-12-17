import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  WaterfallRenderer, defaultWaterfallAutoRef, defaultWaterfallOptions, prepareWaterfallRow, type WaterfallFrameIdentity,
} from '../waterfall-renderer';
import { replaceSpectrumPeak, spectrumAverage, spectrumDisplayAmplitude } from '../spectrum-renderer';
import { defaultStackedTraceSettings } from '../stacked-trace-geometry';
import { StackedTraceRenderer } from '../stacked-trace-renderer';
import { estimateNoiseFloor } from '../noise-floor';
import { countTypedArrays, webglFixture } from './webgl-fixture';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

const options = { ...defaultWaterfallOptions, centerHz: 14_050_000, spanHz: 100_000 };

const carrierBin = 237;
const noise = Uint8Array.from({ length: 475 }, (_, i) => Math.abs(i - carrierBin) < 4 ? 10 : 9 + i % 3);
const carrier = noise.slice();
carrier[carrierBin] = 60;

function profile(row: Uint8Array, shade: (sample: number) => number, shadeBeforeLerp = false) {
  return (distance: number): number => {
    const bin = carrierBin + distance;
    const left = Math.floor(bin);
    const weight = bin - left;
    return shadeBeforeLerp
      ? shade(row[left]) * (1 - weight) + shade(row[left + 1]) * weight
      : shade(row[left] * (1 - weight) + row[left + 1] * weight);
  };
}

function measure(row: Uint8Array, pulse: Uint8Array, shade: (sample: number) => number, shadeBeforeLerp = false) {
  const signal = profile(row, shade, shadeBeforeLerp);
  const floor = shade(noise[carrierBin]);
  const width = (db: number): number => {
    const threshold = floor + (signal(0) - floor) * 10 ** (db / 20);
    let lo = 0, hi = 3;
    for (let i = 0; i < 25; i++) {
      const mid = (lo + hi) / 2;
      if (signal(mid) >= threshold) lo = mid;
      else hi = mid;
    }
    return Number((lo + hi).toFixed(3));
  };
  const retention = (shade(pulse[carrierBin]) - floor) / (shade(carrier[carrierBin]) - floor);
  return [width(-6), width(-20), Number((100 * retention).toFixed(1))];
}

function measurePanorama(stackedSteady: Uint8Array, stackedPulse: Uint8Array) {
  const averaged = carrier.map((sample, i) => spectrumAverage(sample, noise[i]));
  const traceShade = (sample: number) => spectrumDisplayAmplitude(sample, 0);

  const waterState = Float32Array.from(noise);
  const waterPulse = noise.slice();
  prepareWaterfallRow(carrier, 0, waterState, waterPulse, options.temporalSmoothing !== false);
  const waterSteady = noise.slice();
  for (let i = 0; i < 64; i++) prepareWaterfallRow(carrier, 0, waterState, waterSteady, options.temporalSmoothing !== false);
  const waterFloor = estimateNoiseFloor(noise);
  const waterShade = (sample: number) => {
    const adjusted = sample - waterFloor + defaultWaterfallAutoRef * (40 / 60);
    return Math.floor(Math.sqrt(Math.min(1, Math.max(0, adjusted / 80))) * 255) / 255;
  };

  const stackedFloor = waterFloor - defaultStackedTraceSettings.floorDrop;
  const stackedShade = (sample: number) => Math.min(1, Math.max(0, (sample - stackedFloor) / 80)) ** 0.7;

  return {
    trace: measure(carrier, averaged, traceShade),
    held: measure(carrier, carrier, traceShade, true),
    waterfall: measure(waterSteady, waterPulse, waterShade),
    stacked: measure(stackedSteady, stackedPulse, stackedShade),
    noiseColor: Math.max(...noise.map(sample => 255 * waterShade(sample))),
    carrierColor: waterShade(waterSteady[carrierBin]),
  };
}

it('measures the default panorama carrier widths and pulse height', () => {
  const f = webglFixture(2375, 100);
  const stacked = new StackedTraceRenderer(f.canvas, options);
  const history = () => Uint8Array.from(uploadedRows(f).at(-2)!.bytes);
  const period = defaultStackedTraceSettings.rowPeriodMs;
  stacked.pushRow(noise, options, 0);
  stacked.pushRow(carrier, options, period / 2);
  stacked.pushRow(noise, options, period);
  const pulse = history();
  for (let i = 2; i <= 65; i++) stacked.pushRow(carrier, options, i * period);
  const measured = measurePanorama(history(), pulse);

  // Node baseline at 302c1d10f9 using these same inputs: -6 dB width, -20 dB width, pulse %.
  // 2D AVG [1.208, 1.876, 9.7], PEAK [0.998, 1.800, 100].
  // Waterfall [2.340, 3.721, 35.4], stacked history [2.116, 3.663, 36.3].
  for (const [halfHeight, skirt] of [measured.trace, measured.waterfall, measured.stacked]) {
    expect(halfHeight).toBeGreaterThanOrEqual(1);
    expect(halfHeight).toBeLessThanOrEqual(2);
    expect(skirt).toBeLessThan(2);
  }
  expect(measured.trace[2]).toBeGreaterThanOrEqual(80);
  expect(measured.held[0]).toBeCloseTo(1, 2);
  expect(measured.held[1]).toBeLessThan(2);
  expect(measured.held[2]).toBe(100);
  expect(replaceSpectrumPeak(10, 60, 150)).toBe(false);
  expect(replaceSpectrumPeak(10, 60, 151)).toBe(true);
  expect(measured.stacked[2]).toBeGreaterThanOrEqual(65);
  expect(measured.waterfall[2]).toBeGreaterThan(35.4);
  expect(measured.noiseColor).toBe(0);
  expect(measured.carrierColor).toBeGreaterThan(0.7);
});

/** Uploaded ring rows of one pushRow call: [bytes, y] per texSubImage2D. */
function uploadedRows(f: ReturnType<typeof webglFixture>): { bytes: number[]; y: number }[] {
  return f.named('texSubImage2D').map(call => {
    const src = call.args[8] as Uint8Array;
    const offset = call.args[9] as number;
    return { bytes: Array.from(src.subarray(offset, offset + (call.args[4] as number))), y: call.args[3] as number };
  });
}

const expectBytes = (f: ReturnType<typeof webglFixture>, expected: number[][]): void => {
  const rows = uploadedRows(f).map(row => row.bytes);
  expect(rows, JSON.stringify(rows)).toEqual(expected);
};

describe('MOR-4383 waterfall smoothing', () => {
  it('preserves the carrier bin and fills the 3-row group with the first frame', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, options);
    r.pushRow(new Uint8Array([0, 80, 0]));
    expectBytes(f, [[0, 80, 0], [0, 80, 0], [0, 80, 0]]);
    expect(f.named('texSubImage2D').map(call => call.args[3])).toEqual([0, 1, 2]);
    // One draw per delivered frame, not per group row.
    expect(f.named('drawArrays')).toHaveLength(1);
  });

  it('blends the previous frame across the group without spreading its carrier', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, options);
    r.pushRow(new Uint8Array([0, 80, 0]));
    f.calls.length = 0;
    r.pushRow(new Uint8Array([0, 0, 0]));
    expectBytes(f, [[0, 67, 0], [0, 53, 0], [0, 40, 0]]);
  });

  it('runs the temporal IIR at alpha 0.5 per new frame', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, options);
    r.pushRow(new Uint8Array([80, 80, 80]));
    f.calls.length = 0;
    r.pushRow(new Uint8Array([0, 0, 0]));
    expectBytes(f, [[67, 67, 67], [53, 53, 53], [40, 40, 40]]);
    f.calls.length = 0;
    r.pushRow(new Uint8Array([0, 0, 0]));
    // state [20,20,20]; blend from prev [40,40,40]: 1/3 -> 33, 2/3 -> 27.
    expectBytes(f, [[33, 33, 33], [27, 27, 27], [20, 20, 20]]);
  });

  it('resets the smoothing state when span, sample centre or bin count changes', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, options);
    r.pushRow(new Uint8Array([0, 80, 0]));
    r.updateOptions({ spanHz: 200_000 });
    f.calls.length = 0;
    r.pushRow(new Uint8Array([0, 0, 0]));
    // Geometry change: IIR restarts from raw and no previous row blends.
    expectBytes(f, [[0, 0, 0], [0, 0, 0], [0, 0, 0]]);
    r.updateOptions({ spanHz: 200_000, panoramaShiftHz: 1000 });
    f.calls.length = 0;
    r.pushRow(new Uint8Array([80, 0, 0]));
    expectBytes(f, [[80, 0, 0], [80, 0, 0], [80, 0, 0]]);
    f.calls.length = 0;
    r.pushRow(new Uint8Array([0, 80, 0, 0]));
    expectBytes(f, [[0, 80, 0, 0], [0, 80, 0, 0], [0, 80, 0, 0]]);
  });

  it('skips the IIR with temporalSmoothing off and keeps the row-group blend', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, { ...options, temporalSmoothing: false });
    r.pushRow(new Uint8Array([0, 80, 0]));
    f.calls.length = 0;
    r.pushRow(new Uint8Array([0, 0, 0]));
    expectBytes(f, [[0, 53, 0], [0, 27, 0], [0, 0, 0]]);
  });

  it('dedupes repeated frame identities and resets on epoch change', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, options);
    const stream = (seq: number, epoch: number): WaterfallFrameIdentity => ({
      slot: 'radio:0', seq, epoch,
    });
    r.pushRow(new Uint8Array([0, 80, 0]), stream(26_218, 1));
    expect(f.named('texSubImage2D')).toHaveLength(3);
    // Same seq again (registration replay): no new rows, no draw.
    f.calls.length = 0;
    r.pushRow(new Uint8Array([0, 80, 0]), stream(26_218, 1));
    expect(f.calls).toHaveLength(0);
    // Older seq after a newer one: still ignored.
    r.pushRow(new Uint8Array([0, 80, 0]), stream(26_217, 1));
    expect(f.calls).toHaveLength(0);
    // Next seq: one new group.
    r.pushRow(new Uint8Array([0, 80, 0]), stream(26_219, 1));
    expect(f.named('texSubImage2D')).toHaveLength(3);
    // New epoch: processed again, IIR state reset to raw.
    f.calls.length = 0;
    r.pushRow(new Uint8Array([0, 0, 0]), stream(1, 2));
    expectBytes(f, [[0, 0, 0], [0, 0, 0], [0, 0, 0]]);
  });

  it('keeps painting across a MAIN→SUB switch when the new receiver restarts its counter', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, options);
    // Qualified stream identity: hub sequences are per receiver and radio
    // wire epochs stay 0, so only (slot, epoch) tells a new stream from a
    // replay.
    const on = (receiver: number, seq: number): WaterfallFrameIdentity => ({
      slot: `radio:${receiver}`, epoch: 0, seq,
    });
    r.pushRow(new Uint8Array([80, 80, 80]), on(0, 1000));
    expect(f.named('texSubImage2D')).toHaveLength(3);
    f.calls.length = 0;
    // SUB restarts its own counter at 20 < MAIN's 1000: a different stream,
    // so a new row group — not a replay.
    r.pushRow(new Uint8Array([0, 0, 0]), on(1, 20));
    expect(f.named('texSubImage2D')).toHaveLength(3);
    // The stream switch resets the smoothing state like a geometry change:
    expectBytes(f, [[0, 0, 0], [0, 0, 0], [0, 0, 0]]);
    // A valid seq 0 on a fresh stream is a real row, never a replay.
    const g = webglFixture(100, 50);
    const fresh = new WaterfallRenderer(g.canvas, options);
    fresh.pushRow(new Uint8Array([80, 80, 80]), on(0, 0));
    expect(g.named('texSubImage2D')).toHaveLength(3);
  });

  it('allocates no typed arrays per frame after warm-up', () => {
    const f = webglFixture();
    const r = new WaterfallRenderer(f.canvas, options);
    const pixels = new Uint8Array(100).fill(40);
    r.pushRow(pixels);
    const allocated = countTypedArrays();
    for (let i = 0; i < 500; i++) r.pushRow(pixels);
    expect(allocated()).toBe(0);
  });
});

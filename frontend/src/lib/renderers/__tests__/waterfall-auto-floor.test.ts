import { describe, expect, it } from 'vitest';
import {
  WaterfallRenderer, defaultWaterfallOptions, type WaterfallFrameIdentity,
} from '../waterfall-renderer';
import { webglFixture } from './webgl-fixture';

const options = { ...defaultWaterfallOptions, centerHz: 14_050_000, spanHz: 100_000 };

function frame(noise: number, carrier: number): Uint8Array {
  const data = new Uint8Array(100).fill(noise);
  data.fill(carrier, 48, 53);
  return data;
}

function rowLevels(data: Float32Array, row = 0): number[] {
  return Array.from(data.subarray(row * 16 + 11, row * 16 + 13));
}

function latestLevels(f: ReturnType<typeof webglFixture>): number[] {
  return rowLevels(f.named('bufferSubData').at(-1)!.args[2] as Float32Array);
}

const stream = (seq: number, sentAtMs: number, epoch = 1): WaterfallFrameIdentity =>
  ({ slot: 'radio:0', seq, epoch, sentAtMs });

describe('adaptive AUTO waterfall levels', () => {
  it('keeps the fixed mapping for AUTO-off rows and tracks levels for newly enabled rows', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, options);
    r.pushRow(frame(20, 60), stream(1, 0));
    expect(latestLevels(f)).toEqual([0, 0]);
    expect(f.named('uniform1f')).toContainEqual({ name: 'uniform1f', args: ['uAutoFloor', 0] });

    r.updateOptions({ autoFloor: true });
    r.pushRow(frame(22, 62), stream(2, 100));
    const [black, white] = latestLevels(f);
    expect(black).toBeCloseTo(20 + 2 * (1 - Math.exp(-0.1 / 3)), 5);
    expect(white).toBeCloseTo(60 + 2 * (1 - Math.exp(-0.1 / 0.5)), 5);
    expect(f.named('uniform1f')).toContainEqual({ name: 'uniform1f', args: ['uAutoFloor', 1] });

    r.updateOptions({ autoFloor: false });
    r.pushRow(frame(22, 62), stream(3, 200));
    expect(latestLevels(f)).toEqual([0, 0]);
    expect(f.named('uniform1f').at(-1)?.args).toEqual(['uAutoFloor', 0]);
  });

  it('estimates both points from covered bins only', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, {
      ...options, autoFloor: true, coverage: { startHz: 14_050_000, endHz: 14_100_000 },
    });
    const data = new Uint8Array(100);
    data.fill(20, 50, 95);
    data.fill(60, 95);
    r.pushRow(data);
    expect(latestLevels(f)).toEqual([20, 60]);
  });

  it('retains the earlier row’s black and white points after a jump and a resize', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, { ...options, autoFloor: true });
    r.pushRow(frame(20, 60), stream(1, 0));
    expect(latestLevels(f)).toEqual([20, 60]);
    r.pushRow(frame(50, 80), stream(2, 100));
    expect(latestLevels(f)).toEqual([50, 80]);

    f.calls.length = 0;
    r.resize(100, 60);
    const upload = f.named('bufferSubData').find(call => call.args.length === 5)!;
    const metadata = upload.args[2] as Float32Array;
    expect(rowLevels(metadata, 2)).toEqual([20, 60]);
    expect(rowLevels(metadata, 5)).toEqual([50, 80]);
  });

  it('reseeds both points on a new stream and after clear()', () => {
    const f = webglFixture(100, 50);
    const r = new WaterfallRenderer(f.canvas, { ...options, autoFloor: true });
    r.pushRow(frame(20, 60), stream(1, 0));
    r.pushRow(frame(28, 68), stream(1, 100, 2));
    expect(latestLevels(f)).toEqual([28, 68]);
    r.clear();
    r.pushRow(frame(22, 62), stream(2, 200, 2));
    expect(latestLevels(f)).toEqual([22, 62]);
  });
});

import { describe, expect, it } from 'vitest';
import frames from './fixtures/ic705-native-475-7074.json';
import { prepareWaterfallRow, defaultWaterfallOptions } from '../waterfall-renderer';
import { StackedTraceRenderer } from '../stacked-trace-renderer';
import { defaultStackedTraceSettings } from '../stacked-trace-geometry';
import { webglFixture } from './webgl-fixture';

// Three native scope frames of a live IC-705 at 7.074 MHz, +-100 kHz, 475
// points, taken from /api/v1/scope source `radio` without any processing.
// The source draws a carrier as three equal neighbouring points; the
// panorama must not make it wider than that.

const options = { ...defaultWaterfallOptions, centerHz: 7_074_000, spanHz: 200_000 };
const source = (frames.frames as number[][]).map(frame => Uint8Array.from(frame));

describe('native IC-705 frames keep their source width', () => {
  it('has the capture this test is written for', () => {
    expect(frames.points).toBe(475);
    expect(source).toHaveLength(3);
    expect(Array.from(source[0].subarray(166, 172))).toEqual([0, 0, 40, 38, 38, 0]);
  });

  it('waterfall rows hold the source values in every steady frame', () => {
    for (const frame of source) {
      const state = Float32Array.from(frame);
      const row = new Uint8Array(frame.length);
      for (let i = 0; i < 8; i++) prepareWaterfallRow(frame, 0, state, row, true);
      expect(Array.from(row)).toEqual(Array.from(frame));
    }
  });

  it('the 3D history keeps zero points at zero next to a steady carrier', () => {
    const f = webglFixture(2375, 100);
    const stacked = new StackedTraceRenderer(f.canvas, options);
    const period = defaultStackedTraceSettings.rowPeriodMs;
    for (let i = 0; i < 64; i++) stacked.pushRow(source[0], options, i * period);
    const uploads = f.named('texSubImage2D');
    const call = uploads.at(-2)!;
    const src = call.args[8] as Uint8Array;
    const offset = call.args[9] as number;
    const row = Array.from(src.subarray(offset, offset + (call.args[4] as number)));
    // Only the three source points of the carrier are lit around it.
    expect(row.slice(160, 178).map(value => value > 0)).toEqual(
      Array.from(source[0].subarray(160, 178), value => value > 0));
  });
});

import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { parseCurrentScopeFrame } from '../../runtime/scope-frame';
import { prepareWaterfallRow, defaultWaterfallOptions } from '../waterfall-renderer';
import { StackedTraceRenderer } from '../stacked-trace-renderer';
import { defaultStackedTraceSettings } from '../stacked-trace-geometry';
import { webglFixture } from './webgl-fixture';

// Three native scope frames of a live IC-705 at 7.074 MHz, +-100 kHz, 475
// points, as the server sent them on /api/v1/scope (source `radio`), encoded
// by the production v2 encoder from the captured sweeps. The radio draws a
// carrier as three neighbouring points of nearly the same level (here 40, 38, 38); the panorama
// must not make it wider than that.

const capture = readFileSync('src/lib/renderers/__tests__/fixtures/ic705-native-475-7074.frames');
const wires: ArrayBuffer[] = [];
for (let offset = 0; offset < capture.length;) {
  const length = capture.readUInt32LE(offset); offset += 4;
  wires.push(Uint8Array.from(capture.subarray(offset, offset + length)).buffer); offset += length;
}
const frames = wires.map(wire => {
  const parsed = parseCurrentScopeFrame(wire, { source: 'radio', sourceId: 'recording', epoch: 1 });
  if (!parsed.ok || !parsed.frame.pixels) throw new Error('Invalid recording');
  return parsed.frame;
});
const source = frames.map(frame => Uint8Array.from(frame.pixels!));
const options = { ...defaultWaterfallOptions,
  centerHz: (frames[0].viewStartHz + frames[0].viewEndHz) / 2, spanHz: frames[0].viewEndHz - frames[0].viewStartHz };

describe('native IC-705 frames keep their source width', () => {
  it('has the capture this test is written for', () => {
    expect(frames).toHaveLength(3);
    expect(frames[0].width).toBe(475);
    expect([frames[0].viewStartHz, frames[0].viewEndHz]).toEqual([6_974_000, 7_174_000]);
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

  it('the 3D history keeps the dark points next to a steady carrier dark', () => {
    const f = webglFixture(2375, 100);
    const stacked = new StackedTraceRenderer(f.canvas, options);
    const period = defaultStackedTraceSettings.rowPeriodMs;
    for (let i = 0; i < 64; i++) stacked.pushRow(source[0], options, i * period);
    const call = f.named('texSubImage2D').at(-2)!;
    const src = call.args[8] as Uint8Array;
    const offset = call.args[9] as number;
    const row = Array.from(src.subarray(offset, offset + (call.args[4] as number)));
    expect(row.slice(160, 178).map(value => value > 0)).toEqual(
      Array.from(source[0].subarray(160, 178), value => value > 0));
  });
});

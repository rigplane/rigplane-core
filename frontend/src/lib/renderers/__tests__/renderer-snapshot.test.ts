// MOR-5011: the WebGL panes are created without preserveDrawingBuffer, so a
// snapshot must read the buffer back in the same task as the draw that
// filled it; a read in a later task can see a cleared buffer.
import { describe, expect, it } from 'vitest';
import { WaterfallRenderer, defaultWaterfallOptions } from '../waterfall-renderer';
import { StackedTraceRenderer } from '../stacked-trace-renderer';
import { defaultStackedTraceSettings } from '../stacked-trace-geometry';
import { webglFixture } from './webgl-fixture';

const options = { ...defaultWaterfallOptions, centerHz: 14_050_000, spanHz: 100_000 };

function readbackFollowsDraw(f: ReturnType<typeof webglFixture>, from: number): void {
  // isContextLost only queries; it cannot change the buffer.
  const names = f.calls.slice(from).map(call => call.name).filter(name => name !== 'isContextLost');
  const read = names.lastIndexOf('readPixels');
  expect(read).toBeGreaterThan(names.lastIndexOf('drawArrays'));
  expect(names.lastIndexOf('drawArrays')).toBeGreaterThanOrEqual(0);
  // Nothing between the draw and the read may change what is on the buffer.
  expect(names.slice(names.lastIndexOf('drawArrays') + 1, read)).toEqual([]);
}

describe('waterfall renderer snapshot', () => {
  it('repaints and reads the drawing buffer back in the same call', () => {
    const f = webglFixture(4, 3);
    const r = new WaterfallRenderer(f.canvas, options);
    r.pushRow(new Uint8Array(4).fill(40));
    const from = f.calls.length;
    const frame = r.snapshot();
    readbackFollowsDraw(f, from);
    expect(f.named('readPixels').at(-1)!.args.slice(0, 6)).toEqual([0, 0, 4, 3, f.gl.RGBA, f.gl.UNSIGNED_BYTE]);
    expect(frame).not.toBeNull();
    expect([frame!.width, frame!.height, frame!.data.length]).toEqual([4, 3, 4 * 3 * 4]);
  });

  it('refuses a lost context instead of returning a black picture', () => {
    const f = webglFixture(4, 3);
    const r = new WaterfallRenderer(f.canvas, options);
    Object.defineProperty(f.gl, 'isContextLost', { value: () => true });
    expect(() => r.snapshot()).toThrow(expect.objectContaining({ reason: 'context_lost' }));
    expect(f.named('readPixels')).toHaveLength(0);
  });

  it('reads nothing while unsized or after destroy', () => {
    const unsized = webglFixture(0, 0);
    expect(new WaterfallRenderer(unsized.canvas, options).snapshot()).toBeNull();
    expect(unsized.named('readPixels')).toHaveLength(0);
    const f = webglFixture(4, 3);
    const r = new WaterfallRenderer(f.canvas, options);
    r.destroy();
    expect(r.snapshot()).toBeNull();
    expect(f.named('readPixels')).toHaveLength(0);
  });
});

describe('stacked-trace renderer snapshot', () => {
  it('paints the stack for the given time and reads it back in the same call', () => {
    const f = webglFixture(200, 100);
    const r = new StackedTraceRenderer(f.canvas, options, { ...defaultStackedTraceSettings, rows: 4 });
    r.pushRow(new Uint8Array(475).fill(40), options, 0);
    const from = f.calls.length;
    const frame = r.snapshot(10);
    readbackFollowsDraw(f, from);
    expect([frame!.width, frame!.height]).toEqual([200, 100]);
    r.destroy();
    expect(r.snapshot(20)).toBeNull();
  });

  it('refuses a lost context instead of returning a black picture', () => {
    const f = webglFixture(200, 100);
    const r = new StackedTraceRenderer(f.canvas, options, { ...defaultStackedTraceSettings, rows: 4 });
    Object.defineProperty(f.gl, 'isContextLost', { value: () => true });
    expect(() => r.snapshot(10)).toThrow(expect.objectContaining({ reason: 'context_lost' }));
    expect(f.named('readPixels')).toHaveLength(0);
  });
});

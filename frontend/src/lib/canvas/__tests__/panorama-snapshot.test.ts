import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  PANORAMA_SNAPSHOT_JPEG_QUALITY, PanoramaSnapshotError, bindPanoramaSnapshotSource, capturePanoramaSnapshot, composePanorama,
  fitToWidth, readDrawingBuffer,
  type PanoramaLayer, type PanoramaSnapshotEnvironment, type PanoramaSnapshotSource, type PixelFrame,
} from '../panorama-snapshot';

/** A 2D canvas that records how it was sized, drawn and encoded. */
function recordingCanvas(blob: Blob | null = new Blob(['jpeg'], { type: 'image/jpeg' })) {
  const canvas = document.createElement('canvas');
  const draws: Array<{ image: unknown; dx: number; dy: number; dw: number; dh: number }> = [];
  const puts: Uint8ClampedArray[] = [];
  const ctx = {
    imageSmoothingEnabled: false, imageSmoothingQuality: 'low',
    drawImage: (image: unknown, dx: number, dy: number, dw: number, dh: number) => { draws.push({ image, dx, dy, dw, dh }); },
    createImageData: (width: number, height: number) => ({ width, height, data: new Uint8ClampedArray(width * height * 4) }),
    putImageData: (pixels: ImageData) => { puts.push(pixels.data.slice()); },
  };
  Object.defineProperty(canvas, 'getContext', { value: (kind: string) => kind === '2d' ? ctx : null });
  const toBlob = vi.fn((done: BlobCallback) => done(blob));
  Object.defineProperty(canvas, 'toBlob', { value: toBlob });
  return { canvas, ctx, draws, puts, toBlob };
}

function environment(blob?: Blob | null) {
  const made: ReturnType<typeof recordingCanvas>[] = [];
  const env: PanoramaSnapshotEnvironment = {
    createCanvas: () => { const next = recordingCanvas(blob); made.push(next); return next.canvas; },
    now: () => new Date('2026-11-29T21:00:00.000Z'),
  };
  return { env, made };
}

const frame = (width: number, height: number): PixelFrame =>
  ({ width, height, data: new Uint8ClampedArray(width * height * 4).fill(7) });
const pane = (width: number, height: number): PanoramaLayer => ({ width, height, images: [frame(width, height)] });

const unbinds: Array<() => void> = [];
function bind(source: PanoramaSnapshotSource): void { unbinds.push(bindPanoramaSnapshotSource(source)); }

afterEach(() => {
  while (unbinds.length) unbinds.pop()!();
  vi.restoreAllMocks();
});

describe('fitToWidth', () => {
  it('downscales to the bound keeping the aspect and never upscales', () => {
    expect(fitToWidth(2048, 600, 1024)).toEqual({ width: 1024, height: 300 });
    expect(fitToWidth(1500, 401, 1000)).toEqual({ width: 1000, height: 267 });
    expect(fitToWidth(800, 300, 1024)).toEqual({ width: 800, height: 300 });
    expect(fitToWidth(4000, 1, 1024)).toEqual({ width: 1024, height: 1 });
  });
});

describe('readDrawingBuffer', () => {
  it('turns the bottom-first WebGL rows into top-first RGBA', () => {
    const gl = {
      RGBA: 11, UNSIGNED_BYTE: 12, isContextLost: () => false,
      readPixels: vi.fn((_x: number, _y: number, width: number, height: number, _f: number, _t: number, out: Uint8Array) => {
        // Row r (counted from the bottom) is filled with r.
        for (let row = 0; row < height; row++) out.fill(row, row * width * 4, (row + 1) * width * 4);
      }),
    } as unknown as WebGL2RenderingContext;
    const result = readDrawingBuffer(gl, 2, 3);
    expect(gl.readPixels).toHaveBeenCalledWith(0, 0, 2, 3, 11, 12, expect.any(Uint8Array));
    expect([result.data[0], result.data[8], result.data[16]]).toEqual([2, 1, 0]);
  });
});

describe('readDrawingBuffer on a lost context', () => {
  it('refuses with context_lost instead of returning the zeroed buffer', () => {
    const readPixels = vi.fn();
    const lost = { RGBA: 11, UNSIGNED_BYTE: 12, isContextLost: () => true, readPixels } as unknown as WebGL2RenderingContext;
    expect(() => readDrawingBuffer(lost, 2, 2)).toThrow(expect.objectContaining({ reason: 'context_lost' }));
    expect(readPixels).not.toHaveBeenCalled();
    // Lost between the draw and the end of the read: the read gave zeros.
    let checks = 0;
    const losing = { RGBA: 11, UNSIGNED_BYTE: 12, isContextLost: () => checks++ > 0, readPixels } as unknown as WebGL2RenderingContext;
    expect(() => readDrawingBuffer(losing, 2, 2)).toThrow(PanoramaSnapshotError);
    expect(readPixels).toHaveBeenCalledTimes(1);
  });
});

describe('composePanorama', () => {
  it('stacks spectrum above waterfall at one width fitted to the bound', () => {
    const { env, made } = environment();
    const chrome = document.createElement('canvas');
    const spectrum: PanoramaLayer = { width: 2000, height: 400, images: [frame(2000, 400), chrome] };
    const canvas = composePanorama([spectrum, pane(2000, 1000)], 1000, env);
    expect([canvas.width, canvas.height]).toEqual([1000, 700]);
    const out = made.find(entry => entry.canvas === canvas)!;
    expect(out.draws.map(({ dx, dy, dw, dh }) => [dx, dy, dw, dh])).toEqual([
      [0, 0, 1000, 200], [0, 0, 1000, 200], [0, 200, 1000, 500]]);
    // The chrome canvas is drawn as it is, above the read-back scene.
    expect(out.draws[1].image).toBe(chrome);
    expect(out.ctx.imageSmoothingQuality).toBe('high');
  });
});

describe('capturePanoramaSnapshot', () => {
  it('resolves to null with a reason when no panorama is mounted or visible', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { env } = environment();
    expect(await capturePanoramaSnapshot({}, env)).toBeNull();
    bind({ receiver: () => 0, layers: () => [] });
    expect(await capturePanoramaSnapshot(undefined, env)).toBeNull();
    expect(warn.mock.calls.map(call => call[0])).toEqual(['panorama_snapshot.no_panorama', 'panorama_snapshot.no_panorama']);
  });

  it('captures the first panorama that shows a pane, encoded as JPEG by default', async () => {
    const { env, made } = environment();
    bind({ receiver: () => 0, layers: () => [] });
    bind({ receiver: () => 1, layers: () => [pane(1600, 300), pane(1600, 500)] });
    const snapshot = await capturePanoramaSnapshot({}, env);
    expect(snapshot).toMatchObject({ width: 1024, height: 192 + 320, capturedAt: '2026-11-29T21:00:00.000Z', receiver: 1 });
    expect(snapshot!.blob).toBeInstanceOf(Blob);
    const out = made.find(entry => entry.canvas.width === 1024)!;
    expect(out.toBlob).toHaveBeenCalledWith(expect.any(Function), 'image/jpeg', PANORAMA_SNAPSHOT_JPEG_QUALITY);
  });

  it('honours maxWidth and PNG, and leaves receiver out when the pane shows none', async () => {
    const { env, made } = environment(new Blob(['png'], { type: 'image/png' }));
    bind({ receiver: () => null, layers: () => [pane(800, 200)] });
    const snapshot = await capturePanoramaSnapshot({ maxWidth: 400, format: 'image/png' }, env);
    expect(snapshot).toMatchObject({ width: 400, height: 100 });
    expect(snapshot).not.toHaveProperty('receiver');
    expect(made.find(entry => entry.canvas.width === 400)!.toBlob).toHaveBeenCalledWith(expect.any(Function), 'image/png', PANORAMA_SNAPSHOT_JPEG_QUALITY);
  });

  it('never rejects: invalid options, a failing pane and a failed encode become null', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { env } = environment(null);
    expect(await capturePanoramaSnapshot({ maxWidth: 0 }, env)).toBeNull();
    expect(await capturePanoramaSnapshot({ format: 'image/webp' as 'image/png' }, env)).toBeNull();
    bind({ receiver: () => 0, layers: () => [pane(100, 50)] });
    expect(await capturePanoramaSnapshot({}, env)).toBeNull();
    unbinds.pop()!();
    bind({ receiver: () => 0, layers: () => { throw new Error('lost context'); } });
    expect(await capturePanoramaSnapshot({}, env)).toBeNull();
    expect(warn.mock.calls.map(call => call[0])).toEqual([
      'panorama_snapshot.invalid_options', 'panorama_snapshot.invalid_options',
      'panorama_snapshot.encode_failed', 'panorama_snapshot.capture_failed']);
  });

  it('reports a lost context as context_lost', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    bind({ receiver: () => 0, layers: () => { throw new PanoramaSnapshotError('context_lost'); } });
    expect(await capturePanoramaSnapshot({}, environment().env)).toBeNull();
    expect(warn.mock.calls.map(call => call[0])).toEqual(['panorama_snapshot.context_lost']);
  });

  it('shares one in-flight capture between concurrent callers with the same options', async () => {
    const { env } = environment();
    const layers = vi.fn(() => [pane(100, 50)]);
    bind({ receiver: () => 0, layers });
    const first = capturePanoramaSnapshot({}, env);
    const second = capturePanoramaSnapshot({ maxWidth: 1024, format: 'image/jpeg' }, env);
    const other = capturePanoramaSnapshot({ format: 'image/png' }, env);
    expect(second).toBe(first);
    const [a, b, c] = await Promise.all([first, second, other]);
    expect(b).toBe(a);
    expect(c).not.toBe(a);
    expect(layers).toHaveBeenCalledTimes(2);
    // Once settled, the next call captures afresh.
    const later = await capturePanoramaSnapshot({}, env);
    expect(later).not.toBe(a);
    expect(layers).toHaveBeenCalledTimes(3);
  });

  it('forgets a panorama once it is unbound', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { env } = environment();
    const unbind = bindPanoramaSnapshotSource({ receiver: () => 0, layers: () => [pane(100, 50)] });
    expect(await capturePanoramaSnapshot({}, env)).not.toBeNull();
    unbind();
    expect(await capturePanoramaSnapshot({}, env)).toBeNull();
  });
});

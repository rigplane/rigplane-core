// Panorama snapshot (MOR-5011): one still picture of the panorama as the
// operator sees it — the spectrum pane above the waterfall — for a local
// extension that needs it. Each mounted panorama binds a source; a capture
// reads every visible pane back in one task and encodes the composite.

/** RGBA pixels, top row first. */
export interface PixelFrame {
  readonly width: number;
  readonly height: number;
  readonly data: Uint8ClampedArray;
}

/**
 * One pane at its backing size. `images` are painted bottom to top, each
 * stretched over the pane (a WebGL scene and the 2D chrome drawn above it).
 */
export interface PanoramaLayer {
  readonly width: number;
  readonly height: number;
  readonly images: readonly (PixelFrame | HTMLCanvasElement)[];
}

export interface PanoramaSnapshotSource {
  /** The receiver the panorama shows, null when it shows none (audio FFT, SDR). */
  receiver(): number | null;
  /** The visible panes, top to bottom; empty when none is visible. */
  layers(): PanoramaLayer[];
}

export type PanoramaSnapshotFormat = 'image/jpeg' | 'image/png';

export interface PanoramaSnapshotOptions {
  /** Upper bound of the picture width in pixels (default 1024); never upscales. */
  maxWidth?: number;
  format?: PanoramaSnapshotFormat;
}

export interface PanoramaSnapshot {
  blob: Blob;
  width: number;
  height: number;
  /** ISO 8601 time of the readback. */
  capturedAt: string;
  receiver?: number;
}

export type PanoramaSnapshotFailure =
  'invalid_options' | 'no_panorama' | 'context_lost' | 'capture_failed' | 'encode_failed';

/** A pane that cannot give a true picture; the capture resolves to null with this reason. */
export class PanoramaSnapshotError extends Error {
  constructor(readonly reason: PanoramaSnapshotFailure) { super(`panorama snapshot: ${reason}`); }
}

export const PANORAMA_SNAPSHOT_DEFAULT_MAX_WIDTH = 1024;
export const PANORAMA_SNAPSHOT_JPEG_QUALITY = 0.85;

/**
 * Reads the WebGL drawing buffer back as top-first RGBA. A context created
 * without `preserveDrawingBuffer` keeps the buffer only until the browser
 * presents it, so the caller reads in the same task as its draw call. A lost
 * context draws and reads nothing (zeros), so it throws `context_lost`
 * instead of handing back a black picture.
 */
export function readDrawingBuffer(gl: WebGL2RenderingContext, width: number, height: number): PixelFrame {
  if (gl.isContextLost()) throw new PanoramaSnapshotError('context_lost');
  const raw = new Uint8Array(width * height * 4);
  gl.readPixels(0, 0, width, height, gl.RGBA, gl.UNSIGNED_BYTE, raw);
  if (gl.isContextLost()) throw new PanoramaSnapshotError('context_lost');
  // WebGL rows start at the bottom; a 2D canvas expects the top row first.
  const data = new Uint8ClampedArray(raw.length), stride = width * 4;
  for (let y = 0; y < height; y++) data.set(raw.subarray((height - 1 - y) * stride, (height - y) * stride), y * stride);
  return { width, height, data };
}

/** The size of a `width` × `height` picture fitted to `maxWidth`, keeping its aspect. */
export function fitToWidth(width: number, height: number, maxWidth: number): { width: number; height: number } {
  if (width <= maxWidth) return { width, height };
  return { width: maxWidth, height: Math.max(1, Math.round(height * maxWidth / width)) };
}

const sources: PanoramaSnapshotSource[] = [];

/** Binds a mounted panorama; the first bound one that shows a pane is captured. */
export function bindPanoramaSnapshotSource(source: PanoramaSnapshotSource): () => void {
  sources.push(source);
  return () => {
    const index = sources.indexOf(source);
    if (index >= 0) sources.splice(index, 1);
  };
}

export interface PanoramaSnapshotEnvironment {
  createCanvas(): HTMLCanvasElement;
  now(): Date;
}

const browser: PanoramaSnapshotEnvironment = {
  createCanvas: () => document.createElement('canvas'),
  now: () => new Date(),
};

function context(canvas: HTMLCanvasElement): CanvasRenderingContext2D {
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('no 2D context');
  return ctx;
}

function drawable(image: PixelFrame | HTMLCanvasElement, env: PanoramaSnapshotEnvironment): HTMLCanvasElement {
  if (!('data' in image)) return image;
  const scratch = env.createCanvas();
  scratch.width = image.width; scratch.height = image.height;
  const ctx = context(scratch), pixels = ctx.createImageData(image.width, image.height);
  pixels.data.set(image.data);
  ctx.putImageData(pixels, 0, 0);
  return scratch;
}

/** Stacks the panes top to bottom at one width, fitted to `maxWidth`. */
export function composePanorama(
  layers: readonly PanoramaLayer[], maxWidth: number, env: PanoramaSnapshotEnvironment = browser,
): HTMLCanvasElement {
  const width = fitToWidth(Math.max(...layers.map(layer => layer.width)), 1, maxWidth).width;
  // Panes share the panorama's width; each keeps its own aspect at that width.
  const rows = layers.map(layer => Math.max(1, Math.round(layer.height * width / layer.width)));
  const canvas = env.createCanvas();
  canvas.width = width; canvas.height = rows.reduce((sum, height) => sum + height, 0);
  const ctx = context(canvas);
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = 'high';
  let y = 0;
  layers.forEach((layer, index) => {
    for (const image of layer.images) ctx.drawImage(drawable(image, env), 0, y, width, rows[index]);
    y += rows[index];
  });
  return canvas;
}

function encode(canvas: HTMLCanvasElement, format: PanoramaSnapshotFormat): Promise<Blob | null> {
  return new Promise(resolve => canvas.toBlob(resolve, format, PANORAMA_SNAPSHOT_JPEG_QUALITY));
}

function refuse(reason: PanoramaSnapshotFailure, detail?: unknown): null {
  console.warn(`panorama_snapshot.${reason}`, ...(detail === undefined ? [] : [detail]));
  return null;
}

function failure(error: unknown): null {
  return error instanceof PanoramaSnapshotError ? refuse(error.reason) : refuse('capture_failed', error);
}

/** Captures in flight, by their options; concurrent calls with the same options share one. */
const inFlight = new Map<string, Promise<PanoramaSnapshot | null>>();

/**
 * Never rejects: every failure resolves to null with a `panorama_snapshot.<reason>`
 * warning. Calls made while a capture with the same options is in flight get
 * that capture's promise, so every such caller receives the same result.
 */
export function capturePanoramaSnapshot(
  options?: PanoramaSnapshotOptions, env: PanoramaSnapshotEnvironment = browser,
): Promise<PanoramaSnapshot | null> {
  let maxWidth: unknown, format: unknown;
  try {
    maxWidth = options?.maxWidth ?? PANORAMA_SNAPSHOT_DEFAULT_MAX_WIDTH;
    format = options?.format ?? 'image/jpeg';
  } catch (error) { return Promise.resolve(refuse('invalid_options', error)); }
  if (!Number.isInteger(maxWidth) || (maxWidth as number) < 1 || (format !== 'image/jpeg' && format !== 'image/png')) {
    return Promise.resolve(refuse('invalid_options'));
  }
  const key = `${maxWidth}|${format}`;
  const running = inFlight.get(key);
  if (running) return running;
  const next = capture(maxWidth as number, format, env).catch(failure)
    .finally(() => { if (inFlight.get(key) === next) inFlight.delete(key); });
  inFlight.set(key, next);
  return next;
}

async function capture(
  maxWidth: number, format: PanoramaSnapshotFormat, env: PanoramaSnapshotEnvironment,
): Promise<PanoramaSnapshot | null> {
  let composed: HTMLCanvasElement | null = null, receiver: number | null = null, capturedAt = '';
  try {
    for (const source of [...sources]) {
      const layers = source.layers();
      if (layers.length === 0) continue;
      capturedAt = env.now().toISOString();
      receiver = source.receiver();
      composed = composePanorama(layers, maxWidth, env);
      break;
    }
  } catch (error) {
    return failure(error);
  }
  if (!composed) return refuse('no_panorama');
  let blob: Blob | null;
  try { blob = await encode(composed, format); } catch (error) { return refuse('encode_failed', error); }
  if (!blob) return refuse('encode_failed');
  return { blob, width: composed.width, height: composed.height, capturedAt,
    ...(receiver === null ? {} : { receiver }) };
}

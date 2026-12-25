import { expect, test, type Locator, type Page } from '@playwright/test';
import type { ServerState } from '../../../src/lib/types/state';
import type { WsCommand } from '../../../src/lib/types/protocol';
import type { RadioIntent } from '../../../src/lib/runtime/commands/radio-intents';
import { ADAPTIVE_LEVELS } from '../../../src/lib/renderers/noise-floor';
import { parseCurrentScopeFrame } from '../../../src/lib/runtime/scope-frame';
import { DEFAULT_WORKSPACE } from '../../../src/presentation/workspace/contract';
import { openPanorama } from './panorama-ready';
import { watchScopeFrames } from './panorama-passband-probe';
import { journeyPort, startJourneyServer } from './server-process';

const PORT = journeyPort(18983);
// The simulator's ripple band flips every three sweeps: fourteen sweeps cover two full cycles and stay quick on a slow runner.
const SMOOTHING_SWEEPS = 14;
// MockIcomRadio defaults MAIN to mid speed (0x01), with a 0.120 s gap in _SCOPE_GAP_S.
const SCOPE_SWEEP_PERIOD_MS = 120;
const BASE_URL = `http://127.0.0.1:${PORT}`;
const WATERFALL_CANVAS = '.waterfall-history canvas';
const DARK = '0,16,32,255';
const FIXED_FLOOR_AT_5DB = '15,255,0,255';
const FIXED_FLOOR_AT_0DB = '0,241,41,255';
// The simulator's five carrier bins leave P99 at the floor. White is
// floor + 27 steps; the 5 dB nudge moves the background by 10/3 steps.
const CARRIER_AT_WHITE = '255,0,0,255';
const FLOOR_NUDGED_5DB = '0,56,140,255';

interface TraceSample { sweepId: string; floor: number; ripple: number; carrier: number; height: number }
declare global {
  interface Window {
    waterfallTraceSamples: TraceSample[];
    waterfallCaptureRequest: number;
    waterfallCaptureSerial: number;
    waterfallSweepBuffer: {
      start(): void;
      releaseNext(): string | null;
      stop(): void;
      hold(): void;
      discard(): void;
    };
  }
}

function median(values: number[]): number {
  return values.sort((a, b) => a - b)[Math.floor(values.length / 2)]!;
}

async function watchTrace(page: Page) {
  const sweeps: Array<{ floor: number; ripple: number; carrier: number }> = [];
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== '/api/v1/scope') return;
    socket.on('framereceived', ({ payload }) => {
      if (typeof payload === 'string') return;
      const parsed = parseCurrentScopeFrame(Uint8Array.from(payload).buffer, { source: 'radio', sourceId: 'radio', epoch: 0 });
      if (!parsed.ok || parsed.frame.receiver !== 0 || !parsed.frame.pixels?.length) return;
      const pixels = parsed.frame.pixels;
      const at = (fraction: number) => pixels[Math.floor(pixels.length * fraction)]!;
      sweeps.push({ floor: at(0.32), ripple: at(0.15), carrier: at(0.5) });
    });
  });
  const installTraceProbe = (parseScopeFrame: typeof parseCurrentScopeFrame, sweepPeriodMs: number) => {
    const samples: TraceSample[] = [];
    window.waterfallTraceSamples = samples;
    const realNow = Date.now;
    const virtual = { active: false, now: 0 };
    Date.now = () => virtual.active ? virtual.now : realNow();

    let pending: Array<{ sweepId: string | null; deliver: () => void }> | null = null;
    let releasedSweepId: string | null = null;
    window.waterfallSweepBuffer = {
      start() {
        pending = [];
        virtual.now = realNow();
        virtual.active = true;
      },
      releaseNext() {
        const sweepIndex = pending?.findIndex(message => message.sweepId !== null) ?? -1;
        if (pending === null || sweepIndex === -1) return null;
        releasedSweepId = pending[sweepIndex]!.sweepId;
        samples.length = 0;
        virtual.now += sweepPeriodMs;
        for (const message of pending.splice(0, sweepIndex + 1)) message.deliver();
        return releasedSweepId;
      },
      stop() {
        const remaining = pending;
        pending = null;
        releasedSweepId = null;
        virtual.active = false;
        for (const message of remaining ?? []) message.deliver();
      },
      hold() {
        if (pending !== null) return;
        pending = [];
      },
      discard() {
        if (pending === null) return;
        pending = null;
        releasedSweepId = null;
      },
    };

    const delivered = new WeakMap<ArrayBuffer, { sweepId: string; offset: number; length: number }>();
    // Hold scope messages in wire order so the next sweep cannot replace the one awaiting paint.
    const NativeWebSocket = window.WebSocket;
    window.WebSocket = class extends NativeWebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols);
        if (new URL(String(url), window.location.href).pathname !== '/api/v1/scope') return;
        this.addEventListener('message', (event: MessageEvent) => {
          if (!event.isTrusted) return;
          const data: unknown = event.data;
          const parsed = data instanceof ArrayBuffer
            ? parseScopeFrame(data, { source: 'radio', sourceId: 'radio', epoch: 0 })
            : null;
          const frame = parsed?.ok ? parsed.frame : null;
          const pixels = frame?.pixels;
          const sweepId = frame && pixels ? JSON.stringify([frame.sourceId, frame.epoch, frame.seq]) : null;
          const markDelivered = () => {
            if (data instanceof ArrayBuffer && pixels && sweepId !== null) {
              delivered.set(data, { sweepId, offset: pixels.byteOffset, length: pixels.length });
            }
          };
          if (pending === null) {
            markDelivered();
            return;
          }
          event.stopImmediatePropagation();
          pending.push({
            sweepId: frame?.source === 'radio' && frame.receiver === 0 ? sweepId : null,
            deliver: () => {
              markDelivered();
              this.dispatchEvent(new MessageEvent('message', { data, origin: event.origin }));
            },
          });
        });
      }
    };

    // SpectrumCanvas gets the context immediately before calling SpectrumRenderer.render.
    let paint: { ctx: CanvasRenderingContext2D; sweepId?: string } | null = null;
    const getContext = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (
      this: HTMLCanvasElement, ...args: Parameters<typeof getContext>
    ) {
      const ctx = getContext.apply(this, args);
      if (ctx instanceof CanvasRenderingContext2D && this.matches('.spectrum-container > canvas')) {
        const activePaint = { ctx };
        paint = activePaint;
        queueMicrotask(() => { if (paint === activePaint) paint = null; });
      }
      return ctx;
    } as typeof getContext;

    // The app parses the same wire buffer into its own pixel view. SpectrumPanel and
    // SpectrumCanvas pass that view through, and render reads its length before averaging.
    window.Uint8Array = new Proxy(Uint8Array, {
      construct(target, args, newTarget) {
        const pixels = Reflect.construct(target, args, newTarget) as Uint8Array;
        const [buffer, offset, length] = args;
        const frame = buffer instanceof ArrayBuffer ? delivered.get(buffer) : undefined;
        if (frame && offset === frame.offset && length === frame.length) {
          Object.defineProperty(pixels, 'length', {
            configurable: true,
            get() {
              if (paint) paint.sweepId = frame.sweepId;
              return frame.length;
            },
          });
        }
        return pixels;
      },
    });

    // The flat trace is one Path2D stroked with the line colour: record its vertices as the real renderer built them.
    const paths = new WeakMap<Path2D, { points: Array<[number, number]>; sweepId: string; ctx: CanvasRenderingContext2D }>();
    const moveTo = Path2D.prototype.moveTo, lineTo = Path2D.prototype.lineTo;
    Path2D.prototype.moveTo = function (this: Path2D, x: number, y: number) {
      if (paint?.sweepId !== undefined) {
        paths.set(this, { points: [[x, y]], sweepId: paint.sweepId, ctx: paint.ctx });
      }
      moveTo.call(this, x, y);
    };
    Path2D.prototype.lineTo = function (this: Path2D, x: number, y: number) {
      paths.get(this)?.points.push([x, y]);
      lineTo.call(this, x, y);
    };
    const stroke = CanvasRenderingContext2D.prototype.stroke;
    CanvasRenderingContext2D.prototype.stroke = function (this: CanvasRenderingContext2D, ...args: [Path2D?]) {
      Reflect.apply(stroke, this, args);
      const path = args[0];
      const trace = path && paths.get(path);
      if (!trace || trace.ctx !== this || trace.points.length < 50
        || String(this.strokeStyle).replace(/\s/g, '') !== 'rgba(210,220,230,0.85)') return;
      if (paint?.ctx === this) paint = null;
      const { points, sweepId } = trace;
      // Cached repaints retain their own identity. Keep the first paint of the release.
      if (pending !== null && (sweepId !== releasedSweepId || samples.length > 0)) return;
      const { a, d } = this.getTransform();
      const { width, height } = this.canvas;
      // Normalised height from the top of the canvas, taken over the vertices within `spread` of a canvas column fraction.
      const near = (fraction: number, spread: number) => points
        .filter(([x]) => Math.abs(x * a / width - fraction) <= spread)
        .map(([, y]) => y * d / height);
      const median = (values: number[]) => values.sort((p, q) => p - q)[values.length >> 1]!;
      const floor = near(0.32, 0.02), ripple = near(0.15, 0.02), carrier = near(0.5, 0.03);
      if (!floor.length || !ripple.length || !carrier.length) return;
      samples.push({ sweepId, floor: median(floor), ripple: median(ripple), carrier: Math.min(...carrier), height });
      if (samples.length > 64) samples.shift();
    };
  };
  await page.addInitScript(`(${installTraceProbe.toString()})(${parseCurrentScopeFrame.toString()}, ${SCOPE_SWEEP_PERIOD_MS});`);
  return sweeps;
}

async function readTrace(page: Page, frames: ReturnType<typeof watchScopeFrames>, count = 5) {
  if (count === SMOOTHING_SWEEPS) {
    try {
      await page.evaluate(() => window.waterfallSweepBuffer.start());
      const samples: TraceSample[] = [];
      for (let i = 0; i < count; i++) {
        let sweepId: string | null = null;
        // Both waits follow the page's own progress (the simulator's next sweep, the page's next paint); the test timeout bounds a page that stops.
        await expect.poll(async () => {
          sweepId = await page.evaluate(() => window.waterfallSweepBuffer.releaseNext());
          return sweepId !== null;
        }, { timeout: 0 }).toBe(true);
        let sample: TraceSample | undefined;
        await expect.poll(async () => {
          sample = await page.evaluate(id => window.waterfallTraceSamples.find(trace => trace.sweepId === id), sweepId);
          return sample !== undefined;
        }, { message: `Painted scope sweep ${sweepId}`, timeout: 0 }).toBe(true);
        samples.push(sample!);
      }
      return samples;
    } finally {
      await page.evaluate(() => window.waterfallSweepBuffer.stop());
    }
  }

  const start = frames.length;
  await page.evaluate(() => { window.waterfallTraceSamples.length = 0; });
  await expect.poll(() => frames.slice(start).filter(frame => frame.pixels).length, { timeout: 0 }).toBeGreaterThanOrEqual(count);
  await expect.poll(() => page.evaluate(() => window.waterfallTraceSamples.length), { timeout: 0 }).toBeGreaterThanOrEqual(count);
  return page.evaluate(size => window.waterfallTraceSamples.slice(-size), count);
}

// Independent expectation for spectrumDisplayAmplitude's fixed transfer.
function fixedY(sample: number, refDb: number): number {
  const adjusted = Math.max(0, Math.min(80, sample + refDb * ADAPTIVE_LEVELS.refStepPerDb));
  return 1 - Math.sqrt(adjusted / 80);
}

function floorStep(samples: TraceSample[]): number {
  // Use the median of the three largest sweep-to-sweep changes so a single outlier cannot set the verdict.
  return samples.slice(1).map((sample, i) => Math.abs(sample.ripple - samples[i]!.ripple))
    .sort((a, b) => b - a)[1]!;
}

async function watchWaterfall(page: Page) {
  await page.addInitScript(() => {
    window.waterfallCaptureRequest = 0;
    window.waterfallCaptureSerial = 0;
    const gl = WebGL2RenderingContext.prototype;
    const draw = gl.drawArrays;
    gl.drawArrays = function (this: WebGL2RenderingContext, ...args: Parameters<typeof draw>) {
      draw.apply(this, args);
      const canvas = this.canvas;
      if (!(canvas instanceof HTMLCanvasElement) || !canvas.closest('.waterfall-history')) return;
      canvas.dataset.drawCount = String(Number(canvas.dataset.drawCount ?? 0) + 1);
      const request = window.waterfallCaptureRequest;
      if (!request) return;
      const width = this.drawingBufferWidth;
      const row = new Uint8Array(width * 4);
      this.readPixels(0, this.drawingBufferHeight - 1, width, 1, this.RGBA, this.UNSIGNED_BYTE, row);
      const colors = Array.from({ length: width }, (_, x) => row.subarray(x * 4, x * 4 + 4).join(','));
      canvas.dataset.floorPixel = colors[Math.floor(width / 4)];
      canvas.dataset.centerPixels = JSON.stringify([...new Set(colors.slice(Math.floor(width * 0.4), Math.ceil(width * 0.6)))]);
      canvas.dataset.captureRequest = String(request);
    };
  });
}

// Capture only while checking pixels; a request is fulfilled by a subsequent real draw.
// The wait ends on what the page draws, not on a clock: a page that stalls past the controller lease
// reconnects and draws the expected pixel seconds late (MOR-5999). The test timeout bounds a page that never does.
async function expectWaterfallPixel(page: Page, kind: 'floor' | 'center', expected: string, options?: { not?: boolean }) {
  const request = await page.evaluate(() => {
    const id = ++window.waterfallCaptureSerial;
    window.waterfallCaptureRequest = id;
    return id;
  });
  try {
    await expect.poll(() => page.evaluate(({ selector, request, kind, expected, negate }) => {
      const canvas = document.querySelector<HTMLCanvasElement>(selector);
      if (canvas?.dataset.captureRequest !== String(request)) return false;
      const value = kind === 'floor' ? canvas.dataset.floorPixel : canvas.dataset.centerPixels;
      if (value === undefined) return false;
      const matches = kind === 'floor' ? value === expected : value.includes(expected);
      return negate ? !matches : matches;
    }, { selector: WATERFALL_CANVAS, request, kind, expected, negate: !!options?.not }),
    { message: `Waterfall ${kind} pixel ${options?.not ? 'other than ' : ''}${expected}`, timeout: 0 }).toBe(true);
  } finally {
    await page.evaluate(id => {
      if (window.waterfallCaptureRequest === id) window.waterfallCaptureRequest = 0;
    }, request);
  }
}

async function afterPaintedRows(page: Page) {
  const readNewRows = await page.evaluateHandle(selector => {
    const initialCanvas = document.querySelector<HTMLCanvasElement>(selector);
    const baseline = Number(initialCanvas?.dataset.drawCount ?? 0);
    return () => {
      const currentCanvas = document.querySelector<HTMLCanvasElement>(selector);
      const drawn = Number(currentCanvas?.dataset.drawCount ?? 0);
      return currentCanvas === initialCanvas ? drawn - baseline : drawn;
    };
  }, WATERFALL_CANVAS);
  try {
    await expect.poll(() => readNewRows.evaluate(read => read()), { timeout: 0 }).toBeGreaterThanOrEqual(3);
  } finally {
    await readNewRows.dispose();
  }
}

async function pageAnswers(page: Page) {
  await page.evaluate(() => new Promise<void>(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));
}

async function importWorkspaceJson(page: Page, json: string) {
  await page.evaluate(() => window.waterfallSweepBuffer.hold());
  try {
    await page.getByRole('button', { name: 'Radio Controls', exact: true }).click({ timeout: 10_000 });
    const settings = page.getByRole('dialog', { name: 'RigPlane / Settings', exact: true });
    // MOR-6325: the workspace controls live on the 'Appearance and tuning' page of the section menu.
    await settings.getByRole('button', { name: 'Appearance and tuning', exact: true }).click({ timeout: 10_000 });

    const fileInput = settings.getByTestId('workspace-import-file');
    const fileName = settings.getByTestId('workspace-import-file-name');
    const rejection = settings.getByTestId('workspace-import-rejected');
    // A successful import shows nothing, so wait for the read that carries it:
    // 'loadend' fires after the panel's 'load' handler has imported the text.
    await page.evaluate(() => {
      const read = FileReader.prototype.readAsText;
      document.documentElement.dataset.workspaceImport = 'pending';
      FileReader.prototype.readAsText = function (blob: Blob, encoding?: string) {
        FileReader.prototype.readAsText = read;
        this.addEventListener('loadend', () => { document.documentElement.dataset.workspaceImport = 'read'; });
        read.call(this, blob, encoding);
      };
    });
    await fileInput.setInputFiles({
      name: 'workspace.json', mimeType: 'application/json', buffer: Buffer.from(json),
    });

    await expect(page.locator('html')).toHaveAttribute('data-workspace-import', 'read', { timeout: 10_000 });
    await expect(fileName).toHaveValue('workspace.json');
    await pageAnswers(page);
    if (await rejection.isVisible()) throw new Error(`Workspace import rejected: ${await rejection.innerText()}`);

    await page.keyboard.press('Escape');
    await expect(settings).toHaveCount(0);
  } finally {
    await page.evaluate(() => window.waterfallSweepBuffer.discard());
  }
}

// Mutate each control at most once; a failed action remains visible as a failure.
async function setPressed(toggle: Locator, pressed: boolean, open: () => Promise<void>) {
  const want = String(pressed);
  await open();
  if (await toggle.getAttribute('aria-pressed', { timeout: 10_000 }) !== want) {
    await toggle.click({ timeout: 10_000 });
  }
  await expect(toggle).toHaveAttribute('aria-pressed', want, { timeout: 10_000 });
}

async function openMore(page: Page, more: Locator) {
  const dialog = page.getByRole('dialog', { name: 'More scope controls' });
  // A controller lease lapse (MOR-5983) removes the key and the panel for a moment and brings MORE back open, so one
  // "is the dialog visible" reading followed by a click can press onto the panel's own backdrop (MOR-6625).
  // Converge instead: press the key only while it says closed, within the 20 s the two waits had before.
  await expect(async () => {
    if (await more.getAttribute('aria-expanded', { timeout: 5_000 }) === 'false') await more.click({ timeout: 5_000 });
    await expect(dialog).toBeVisible({ timeout: 5_000 });
  }).toPass({ timeout: 20_000 });
}

async function radioRef(page: Page) {
  const response = await page.request.get(`${BASE_URL}/api/v1/state`);
  expect(response.ok()).toBe(true);
  return ((await response.json()) as ServerState).scopeControls?.refDb;
}

type RefIntent = Extract<RadioIntent, { name: 'set_scope_ref' }>;
// Fails to compile when `set_scope_ref` gains or loses a parameter, so the probe cannot drift from the intent.
const REF_PARAM_KEYS = { ref: true } satisfies Record<keyof RefIntent['params'], true>;

function decodeRefWrite(payload: string): RefIntent | undefined {
  const message: Partial<WsCommand> | null = JSON.parse(payload);
  if (message?.name !== 'set_scope_ref') return;
  const params = message.params;
  const ref = params?.ref;
  if (message.type !== 'cmd' || typeof message.id !== 'string' || !message.id
    || !params || typeof params !== 'object' || Object.keys(params).some(key => !(key in REF_PARAM_KEYS))
    || typeof ref !== 'number' || !Number.isSafeInteger(ref)) {
    throw new Error(`Malformed REF frame: ${payload}`);
  }
  return { name: message.name, params: { ref }, id: message.id };
}

test('the REF probe rejects malformed command frames', () => {
  const intent = { name: 'set_scope_ref', id: 'ref-1', params: { ref: 5 } } satisfies RefIntent;
  const envelope = { type: 'cmd', ...intent } satisfies WsCommand;
  expect(decodeRefWrite(JSON.stringify(envelope))?.params).toEqual({ ref: 5 });
  for (const malformed of [{ id: 1 }, { params: {} }, { params: { ref: '5' } }, { params: { ref: 5.5 } }]) {
    expect(() => decodeRefWrite(JSON.stringify({ ...envelope, ...malformed }))).toThrow('Malformed REF frame');
  }
});

function watchRefWrites(page: Page): () => number[] {
  const writes: number[] = [];
  const errors: unknown[] = [];
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== '/api/v1/ws') return;
    socket.on('framesent', ({ payload }) => {
      if (typeof payload !== 'string') return;
      try {
        const intent = decodeRefWrite(payload);
        if (intent) writes.push(intent.params.ref);
      } catch (error) {
        errors.push(error);
      }
    });
  });
  return () => {
    if (errors.length) throw errors[0];
    return writes;
  };
}

for (const portrait of [false, true]) {
  test(portrait ? 'portrait REF writes the radio while the waterfall adapts'
    : 'AUTO, REF and AVG move the painted trace from real scope sweeps',
  async ({ page }, info) => {
    // Each trace read waits for real sweeps from the simulator; a loaded runner needs more than the 60 s default.
    test.setTimeout(240_000);
    const server = await startJourneyServer(PORT, 14_250_000,
      ['--model', 'IC-7610', '--evidence', info.outputPath('radio.jsonl')],
      'frontend/tests/e2e/journey/waterfall-auto-floor-server.py');
    try {
      if (portrait) await page.setViewportSize({ width: 390, height: 844 });
      const writes = watchRefWrites(page);
      const frames = watchScopeFrames(page);
      await watchWaterfall(page);
      const sweeps = portrait ? [] : await watchTrace(page);
      await openPanorama(page, `${BASE_URL}/?ui=v2`);
      await expect.poll(() => frames.some(frame => frame.pixels)).toBe(true);
      await expect.poll(() => radioRef(page)).toBe(5);
      const ref = page.getByTestId('scope-ref-value');
      const increase = page.getByTestId('scope-ref').getByRole('button', { name: /^Increase (scope reference|Waterfall offset)$/ });
      const auto = page.getByTestId('scope-auto-floor-toggle');

      if (portrait) {
        await expect(page.locator('.m-layout')).toBeVisible();
        await page.getByRole('tab', { name: 'SCOPE', exact: true }).click({ timeout: 10_000 });
        await expect(auto).toHaveCount(0);
        await afterPaintedRows(page);
        await expectWaterfallPixel(page, 'floor', DARK);
        await expectWaterfallPixel(page, 'center', CARRIER_AT_WHITE);
        await expect(ref).toHaveText('5');
        await increase.click({ timeout: 10_000 });
        await expect(ref).toHaveText('10');
        await expect.poll(() => radioRef(page)).toBe(10);
        await afterPaintedRows(page);
        await expectWaterfallPixel(page, 'floor', DARK, { not: true });
        await afterPaintedRows(page);
        await expectWaterfallPixel(page, 'floor', DARK);
        await expectWaterfallPixel(page, 'center', CARRIER_AT_WHITE);
        expect(writes()).toEqual([10]);
        return;
      }

      await afterPaintedRows(page);
      await expectWaterfallPixel(page, 'floor', DARK);
      await expectWaterfallPixel(page, 'center', CARRIER_AT_WHITE);
      await expect(ref).toHaveText('0');
      const more = page.getByRole('button', { name: 'More scope controls' });
      await openMore(page, more);
      await expect(auto).toHaveAttribute('aria-pressed', 'true');
      await page.keyboard.press('Escape');
      const ticks = page.locator('.db-scale .tick');
      await expect(page.locator('.db-scale .tick:visible')).toHaveCount(0);
      const baseline = await readTrace(page, frames);
      // Two backing pixels cover rasterization and plot rounding. Allow one more percent for the level estimate.
      const pixelTolerance = 2 / Math.min(...baseline.map(sample => sample.height));
      const adaptiveTolerance = pixelTolerance + 0.01;
      const baselineFloor = median(baseline.map(sample => sample.floor));
      expect(Math.abs(baselineFloor - (1 - ADAPTIVE_LEVELS.traceFloorHeight))).toBeLessThan(adaptiveTolerance);
      expect(median(baseline.map(sample => sample.carrier))).toBeLessThan(pixelTolerance);

      await increase.click({ timeout: 10_000 });
      await expect(ref).toHaveText('+5');
      await afterPaintedRows(page);
      await expectWaterfallPixel(page, 'floor', FLOOR_NUDGED_5DB);
      await expectWaterfallPixel(page, 'center', CARRIER_AT_WHITE);
      const nudged = await readTrace(page, frames);
      const raisedBy = baselineFloor - median(nudged.map(sample => sample.floor));
      const expectedRise = (1 - ADAPTIVE_LEVELS.traceFloorHeight) * 5 * ADAPTIVE_LEVELS.refStepPerDb / ADAPTIVE_LEVELS.minRange;
      expect(raisedBy).toBeGreaterThan(0);
      expect(Math.abs(raisedBy - expectedRise)).toBeLessThan(adaptiveTolerance);
      expect(await radioRef(page)).toBe(5);
      expect(writes()).toEqual([]);

      await page.keyboard.press('-');
      await expect(ref).toHaveText('0');
      await afterPaintedRows(page);
      await expectWaterfallPixel(page, 'floor', DARK);
      const reset = await readTrace(page, frames);
      expect(Math.abs(median(reset.map(sample => sample.floor)) - baselineFloor)).toBeLessThan(adaptiveTolerance);
      expect(await radioRef(page)).toBe(5);
      expect(writes()).toEqual([]);

      // AVG while AUTO stays on, the default operator workflow: the ripple band is smoothed with AVG and follows the sweeps without it.
      // AVG and AUTO sit in collapsed MORE sections ("Spectrum trace", "Waterfall"); a section stays open once opened.
      const openMoreSection = async (id: 'trace' | 'waterfall') => {
        const section = page.getByTestId(`scope-more-section-${id}`);
        await openMore(page, more);
        if (!(await section.evaluate(el => (el as HTMLDetailsElement).open))) {
          await section.locator('summary').click({ timeout: 10_000 });
        }
      };
      const openMoreTrace = () => openMoreSection('trace');
      const avgToggle = page.getByRole('dialog', { name: 'More scope controls' }).getByRole('button', { name: 'Average', exact: true });
      await openMoreTrace();
      await expect(avgToggle).toHaveAttribute('aria-pressed', 'true');
      await page.keyboard.press('Escape');
      const adaptiveAveraged = await readTrace(page, frames, SMOOTHING_SWEEPS);
      await setPressed(avgToggle, false, openMoreTrace);
      await page.keyboard.press('Escape');
      const adaptiveRaw = await readTrace(page, frames, SMOOTHING_SWEEPS);
      expect(floorStep(adaptiveAveraged)).toBeLessThan(floorStep(adaptiveRaw) * 0.75);
      await setPressed(avgToggle, true, openMoreTrace);
      await page.keyboard.press('Escape');

      await setPressed(auto, false, () => openMoreSection('waterfall'));
      await expect(ref).toHaveText('5');
      await afterPaintedRows(page);
      await expectWaterfallPixel(page, 'floor', FIXED_FLOOR_AT_5DB);
      await expect(ticks).toHaveText(['0', '-20', '-40', '-60']);
      // The panel closes on any scroll outside it by design; read AVG through the same open step every other MORE use takes.
      await openMoreTrace();
      const avg = page.getByRole('dialog', { name: 'More scope controls' }).getByRole('button', { name: 'Average', exact: true });
      await expect(avg).toHaveAttribute('aria-pressed', 'true');
      await page.keyboard.press('Escape');
      const averaged = await readTrace(page, frames, SMOOTHING_SWEEPS);
      // The simulator already sends 30 at the radio's REF +5, an extra 8 in the ripple band, and 70 at the carrier.
      // With AUTO off the REF goes to the radio and the page adds no nudge (refLevel 0).
      const rawFloor = fixedY(30, 0);
      const rawRipple = fixedY(38, 0);
      const rawCarrier = fixedY(70, 0);
      expect(Math.abs(median(averaged.map(sample => sample.floor)) - rawFloor)).toBeLessThan(pixelTolerance);

      await setPressed(avg, false, openMoreTrace);
      await page.keyboard.press('Escape');
      await expect(ticks).toHaveText(['0', '-20', '-40', '-60']);
      const rawStart = sweeps.length;
      const raw = await readTrace(page, frames, SMOOTHING_SWEEPS);
      const wire = sweeps.slice(rawStart);
      expect([...new Set(wire.map(sweep => sweep.carrier))]).toEqual([70]);
      expect([...new Set(wire.map(sweep => sweep.floor))]).toEqual([30]);
      expect([...new Set(wire.map(sweep => sweep.ripple))].sort((a, b) => a - b)).toEqual([30, 38]);
      for (const sample of raw) {
        expect(Math.min(Math.abs(sample.ripple - rawFloor), Math.abs(sample.ripple - rawRipple))).toBeLessThan(pixelTolerance);
      }
      expect(Math.max(...raw.map(sample => Math.abs(sample.carrier - rawCarrier)))).toBeLessThan(pixelTolerance);
      expect(Math.abs(Math.max(...raw.map(sample => sample.ripple)) - rawFloor)).toBeLessThan(pixelTolerance);
      expect(Math.abs(Math.min(...raw.map(sample => sample.ripple)) - rawRipple)).toBeLessThan(pixelTolerance);
      expect(floorStep(averaged)).toBeLessThan(floorStep(raw) * 0.75);

      await page.keyboard.press('-');
      await expect(ref).toHaveText('0');
      await expect.poll(() => radioRef(page)).toBe(0);
      await afterPaintedRows(page);
      await expectWaterfallPixel(page, 'floor', FIXED_FLOOR_AT_0DB);
      expect(writes()).toEqual([0]);
      await increase.click({ timeout: 10_000 });
      await expect(ref).toHaveText('5');
      await expect.poll(() => radioRef(page)).toBe(5);
      await afterPaintedRows(page);
      await expectWaterfallPixel(page, 'floor', FIXED_FLOOR_AT_5DB);
      expect(writes()).toEqual([0, 5]);

      await importWorkspaceJson(page, JSON.stringify({ ...DEFAULT_WORKSPACE, visibleSurfaces: { 'scope-controls': [] } }));

      const importedAt = frames.length;
      await expect.poll(() => frames.slice(importedAt).some(frame => frame.pixels), { timeout: 30_000 }).toBe(true);
      await expect(more).toHaveCount(0);
      await expect(auto).toHaveCount(0);
      // The user switched AUTO off before the toggle disappeared: that choice holds, the new rows stay on the fixed mapping.
      await afterPaintedRows(page);
      await expectWaterfallPixel(page, 'floor', FIXED_FLOOR_AT_5DB);
      expect(writes()).toEqual([0, 5]);

      // A second import restores the scope controls and rebuilds the panel; the user's AUTO choice must survive that and a page reload.
      await importWorkspaceJson(page, JSON.stringify(DEFAULT_WORKSPACE));
      await openMoreTrace();
      await expect(auto).toHaveAttribute('aria-pressed', 'false');
      await page.keyboard.press('Escape');
      await openPanorama(page, `${BASE_URL}/?ui=v2`);
      await openMoreTrace();
      await expect(auto).toHaveAttribute('aria-pressed', 'false');
    } finally {
      await server.kill();
    }
  });
}

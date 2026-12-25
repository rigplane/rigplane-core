import { expect, test, type Page } from '@playwright/test';
import { parseCurrentScopeFrame } from '../../../src/lib/runtime/scope-frame';
import { journeyPort, startJourneyServer } from './server-process';
import { expectFollowWindowOnVfo, settlePassband, watchScopeFrames } from './panorama-passband-probe';
import { expectPanoramaClean, watchPanoramaErrors } from './panorama-guards';
import { readScopeWriteReceipts } from './panorama-receipt';
import { openPanorama } from './panorama-ready';

/**
 * MOR-4386: the panorama zoom cluster ([-] [+] over [S] [B], bottom-right of
 * the spectrum). IC-705 panorama simulator tuned to 7.200 MHz LSB: S opens
 * the 40 m phone segment of the ARRL band plan, B the whole 40 m band, and
 * the keys halve/double the width. Every wait is on the frames the radio
 * simulator streams.
 */
const PORT = journeyPort(Number(process.env.PANORAMA_ZOOM_OVERLAY_PORT ?? 22340));
const PHONE_40M = [7_125_000, 7_300_000];
const BAND_40M = [7_000_000, 7_300_000];

interface CarrierRow {
  row: number;
  column: number;
  width: number;
}

interface WaterfallFrame {
  view: [number, number];
  hz?: number;
}

type CarrierFrame = WaterfallFrame & { hz: number };

async function watchRetainedCarrier(page: Page) {
  function install(parseFrame: typeof parseCurrentScopeFrame) {
    const root = () => document.documentElement.dataset;
    const scopeFrames = new WeakMap<ArrayBuffer, WaterfallFrame | undefined>();
    let uploadFrame: WaterfallFrame | undefined;
    window.Uint8Array = new Proxy(Uint8Array, {
      construct(target, args: unknown[], newTarget): Uint8Array {
        const bytes = Reflect.construct(target, args, newTarget) as Uint8Array;
        const buffer = args[0];
        if (buffer instanceof ArrayBuffer && scopeFrames.has(buffer)
          && bytes.byteOffset + bytes.byteLength === buffer.byteLength) {
          // WaterfallRenderer passes the source pixels' length directly to texSubImage2D.
          Object.defineProperty(bytes, 'length', {
            get() {
              uploadFrame = scopeFrames.get(buffer);
              return bytes.byteLength;
            },
          });
        }
        return bytes;
      },
    });
    window.WebSocket = class extends WebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols);
        if (new URL(this.url).pathname !== '/api/v1/scope') return;
        this.addEventListener('message', ({ data }) => {
          const carrier = root().zoomCarrier;
          if (!(data instanceof ArrayBuffer)) return;
          scopeFrames.set(data, undefined);
          if (!carrier) return;
          const parsed = parseFrame(data, { source: 'radio', sourceId: 'radio', epoch: 0 });
          if (!parsed.ok || !parsed.frame.pixels) return;
          const { pixels, levels, viewStartHz, viewEndHz } = parsed.frame;
          const view: WaterfallFrame['view'] = [viewStartHz, viewEndHz];
          scopeFrames.set(data, { view });
          pixels.fill(0);
          if (carrier === 'off' || viewEndHz - viewStartHz !== Number(carrier)) return;
          const bin = Math.floor(pixels.length / 4);
          pixels[bin] = levels?.levelMax ?? 80;
          const hz = viewStartHz + (bin + 0.5) / pixels.length * (viewEndHz - viewStartHz);
          scopeFrames.set(data, { view, hz });
          root().zoomCarrierHz = String(hz);
        });
      }
    };

    const gl = WebGL2RenderingContext.prototype;
    const uploads = new WeakMap<WebGL2RenderingContext, number>();
    const pendingPaint = new WeakMap<WebGL2RenderingContext, WaterfallFrame>();
    // A blocking readPixels waits for every queued GPU command: on a slow, software-rendered page
    // that held the main thread for 20 s, the controller heartbeat stopped, the server dropped the
    // session and the reconnect lost the zoom (MOR-5976). Read into a buffer and collect it once
    // the GPU is done, one read at a time.
    // The first draw of another view is read even while one is pending: waiting it out would let
    // the retained row scroll out of the history.
    const reading = new WeakMap<WebGL2RenderingContext, number>();
    const upload = gl.texSubImage2D;
    const draw = gl.drawArrays;
    gl.texSubImage2D = function (this: WebGL2RenderingContext, ...args: unknown[]) {
      Reflect.apply(upload, this, args);
      if (args[5] !== 1) return;
      uploads.set(this, (uploads.get(this) ?? 0) + 1);
      if (uploadFrame) pendingPaint.set(this, uploadFrame);
      else pendingPaint.delete(this);
      uploadFrame = undefined;
    };
    gl.drawArrays = function (this: WebGL2RenderingContext, ...args: Parameters<typeof draw>) {
      draw.apply(this, args);
      const canvas = this.canvas;
      if (!root().zoomCarrier || !(canvas instanceof HTMLCanvasElement) || !canvas.closest('.waterfall-history')) return;
      const { drawingBufferWidth: width, drawingBufferHeight: height } = this;
      const pending = pendingPaint.get(this);
      const span = pending ? pending.view[1]! - pending.view[0]! : undefined;
      if (reading.has(this) && (span === undefined || reading.get(this) === span)) return;
      reading.set(this, span ?? 0);
      const buffer = this.createBuffer();
      this.bindBuffer(this.PIXEL_PACK_BUFFER, buffer);
      this.bufferData(this.PIXEL_PACK_BUFFER, width * height * 4, this.STREAM_READ);
      this.readPixels(0, 0, width, height, this.RGBA, this.UNSIGNED_BYTE, 0);
      this.bindBuffer(this.PIXEL_PACK_BUFFER, null);
      const sync = this.fenceSync(this.SYNC_GPU_COMMANDS_COMPLETE, 0)!;
      this.flush();
      // What the canvas holds at this draw: a retained row's upload number stays the same as
      // its age increases, and the frame is the one uploaded last.
      const newest = uploads.get(this) ?? 0;
      const frame = pendingPaint.get(this);
      pendingPaint.delete(this);
      const collect = () => {
        if (this.clientWaitSync(sync, 0, 0) === this.TIMEOUT_EXPIRED) { setTimeout(collect, 50); return; }
        this.deleteSync(sync);
        const pixels = new Uint8Array(width * height * 4);
        this.bindBuffer(this.PIXEL_PACK_BUFFER, buffer);
        this.getBufferSubData(this.PIXEL_PACK_BUFFER, 0, pixels);
        this.bindBuffer(this.PIXEL_PACK_BUFFER, null);
        this.deleteBuffer(buffer);
        reading.delete(this);
        const rows: CarrierRow[] = [];
        for (let y = height - 1; y >= 0; y--) {
          let first = -1;
          let last = -1;
          for (let x = 0; x < width; x++) {
            if (pixels[(y * width + x) * 4]! < 200) continue;
            if (first === -1) first = x;
            last = x;
          }
          if (first !== -1) rows.push({ row: newest - (height - 1 - y), column: (first + last) / 2, width });
        }
        canvas.dataset.carrierRows = JSON.stringify(rows);
        // The waterfall coalesces incoming frames before uploading new rows. A
        // view-only draw does not upload a row and cannot release the wait.
        if (frame) {
          canvas.dataset.carrierView = JSON.stringify(frame.view);
          if (frame.hz !== undefined && canvas === document.querySelector('.waterfall-history canvas')) {
            canvas.dispatchEvent(new CustomEvent<CarrierFrame>('zoom-carrier-painted', {
              detail: { view: frame.view, hz: frame.hz }, bubbles: true,
            }));
          }
        }
      };
      setTimeout(collect, 0);
    };
  }
  await page.addInitScript(`(${install.toString()})(${parseCurrentScopeFrame.toString()});`);
}

function waitForCarrierPaint(page: Page, span: number): Promise<CarrierFrame> {
  return page.evaluate(zoomSpan => new Promise<CarrierFrame>(resolve => {
    document.addEventListener('zoom-carrier-painted', event => {
      resolve((event as CustomEvent<CarrierFrame>).detail);
    }, { once: true });
    document.documentElement.dataset.zoomCarrier = String(zoomSpan);
  }), span);
}

async function boot(page: import('@playwright/test').Page, info: import('@playwright/test').TestInfo) {
  const server = await startJourneyServer(PORT, 7_200_000,
    ['--model', 'IC-705', '--evidence', info.outputPath('radio.jsonl')], 'tests/e2e/panorama_web_server.py');
  const frames = watchScopeFrames(page);
  await openPanorama(page, `http://127.0.0.1:${PORT}/?ui=v2`);
  await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(10);
  await settlePassband(page, PORT);
  return { server, frames };
}
const width = (frames: Array<{ view: number[] }>) => { const v = frames.at(-1)?.view; return v ? v[1] - v[0] : 0; };

test('IC-705 at 7.200 LSB: S, B and the zoom keys drive the view (MOR-4386)', async ({ page }, info) => {
  const watch = watchPanoramaErrors(page);
  await watchRetainedCarrier(page);
  const { server, frames } = await boot(page, info);
  try {
    const cluster = page.getByTestId('scope-zoom-overlay').first();
    await expect(cluster.getByRole('button')).toHaveText(['−', '+', 'S', 'B']);
    await expect(page.getByTestId('scope-zoom-segment').first()).toHaveAttribute('data-segment-kind', 'phone');

    // The cluster sits in the spectrum area's bottom-right and clear of the axis labels.
    const area = (await page.locator('.spectrum-area').first().boundingBox())!;
    const box = (await cluster.boundingBox())!;
    expect(box.x + box.width).toBeLessThanOrEqual(area.x + area.width);
    expect(box.y + box.height).toBeLessThanOrEqual(area.y + area.height);
    expect(box.x + box.width / 2).toBeGreaterThan(area.x + area.width / 2);
    expect(box.y + box.height / 2).toBeGreaterThan(area.y + area.height / 2);

    // [S]: the 40 m phone segment, edge to edge.
    await page.getByTestId('scope-zoom-segment').first().click({ timeout: 10_000 });
    await expect.poll(() => frames.at(-1)?.view).toEqual(PHONE_40M);
    // [B]: the whole band.
    await page.getByTestId('scope-zoom-band').first().click({ timeout: 10_000 });
    await expect.poll(() => frames.at(-1)?.view).toEqual(BAND_40M);
    // A lit key returns to the VFO-following view.
    await page.getByTestId('scope-zoom-band').first().click({ timeout: 10_000 });
    // CENTER window around the VFO: the 7.200 MHz centre, no longer the band edges.
    await expect.poll(() => { const v = frames.at(-1)?.view; return v ? (v[0]! + v[1]!) / 2 : 0; }).toBe(7_200_000);

    // [+] halves and [-] doubles the visible width.
    let before = 0;
    await expect.poll(() => {
      before = width(frames);
      return before;
    }).toBeGreaterThan(0);
    await page.getByTestId('scope-zoom-in').first().click({ timeout: 10_000 });
    const { view: narrowView, hz } = await test.step('Receive and paint a narrow carrier frame',
      () => waitForCarrierPaint(page, before / 2));
    const canvas = page.locator('.waterfall-history canvas').first();
    const carrierRows = async () => JSON.parse(await canvas.getAttribute('data-carrier-rows') ?? '[]') as CarrierRow[];
    const projected = (width: number, hz: number, [start, end]: number[]) =>
      Math.floor((hz - start!) / (end! - start!) * width);
    const painted = async () => {
      return (await carrierRows()).find(row => Math.abs(row.column - projected(row.width, hz, narrowView)) <= 1);
    };
    let matched: CarrierRow | undefined;
    try {
      await expect.poll(async () => {
        matched = await painted();
        return matched;
      }).toBeDefined();
    } catch (cause) {
      const { currentHz, canvasWidth, rows } = await page.evaluate(() => {
        const canvas = document.querySelector<HTMLCanvasElement>('.waterfall-history canvas');
        return {
          currentHz: document.documentElement.dataset.zoomCarrierHz ?? null,
          canvasWidth: canvas?.width ?? 0,
          rows: JSON.parse(canvas?.dataset.carrierRows ?? '[]') as CarrierRow[],
        };
      });
      const nearest = rows.map(row => ({ column: row.column, projected: projected(row.width, hz, narrowView) }))
        .sort((a, b) => Math.abs(a.column - a.projected) - Math.abs(b.column - b.projected))[0];
      throw new Error(`No waterfall carrier row matched within 1 column. ${JSON.stringify({
        narrowView, paintedFrameHz: hz, 'data-zoom-carrier-hz': currentHz, latestView: frames.at(-1)?.view ?? null,
        carrierRows: rows.length, nearestRowColumn: nearest?.column ?? null,
        projectedColumn: nearest?.projected ?? (canvasWidth ? projected(canvasWidth, hz, narrowView) : null),
      })}`, { cause });
    }
    await page.evaluate(() => { document.documentElement.dataset.zoomCarrier = 'off'; });
    const original = matched!;
    await page.getByTestId('scope-zoom-out').first().click({ timeout: 10_000 });
    let widerView: number[] | undefined;
    // The probe's next read lands when the GPU gets to it, seconds later on a
    // software-rendered page: wait for it, bounded by the test timeout.
    await expect.poll(async () => {
      const { rows, view } = await canvas.evaluate(element => ({
        rows: JSON.parse(element.dataset.carrierRows ?? '[]') as CarrierRow[],
        view: JSON.parse(element.dataset.carrierView ?? 'null') as WaterfallFrame['view'] | null,
      }));
      const retained = rows.find(row => row.row === original.row);
      if (!retained || !view || view[1]! - view[0]! !== before) return Infinity;
      widerView = view;
      return Math.abs(retained.column - projected(retained.width, hz, view));
    }, { message: 'zoom-out did not show the retained carrier row in the wider view', timeout: 0 }).toBeLessThanOrEqual(1);
    expect(Math.abs(original.column - projected(original.width, hz, widerView!))).toBeGreaterThan(1);
    await page.evaluate(() => { delete document.documentElement.dataset.zoomCarrier; });

    expectPanoramaClean(watch);
  } finally {
    await server.kill();
  }
});

/**
 * The cluster never blocks drag-pan (MOR-4386). Its own test so a loaded host,
 * where every page step takes seconds, does not spend the zoom test's budget on it.
 */
test('IC-705 at 7.200 LSB: dragging through the cluster\'s own gap still tunes (MOR-4386)', async ({ page }, info) => {
  const watch = watchPanoramaErrors(page);
  const { server } = await boot(page, info);
  try {
    const cluster = page.getByTestId('scope-zoom-overlay').first();
    await expect(cluster.getByRole('button')).toHaveText(['−', '+', 'S', 'B']);
    const area = (await page.locator('.spectrum-area').first().boundingBox())!;
    const box = (await cluster.boundingBox())!;

    // Drag-pan through the cluster's own gap still tunes (the gap is not a button).
    const gapX = box.x + 28 + 2; const gapY = box.y + 28 + 2;
    const hit = await page.evaluate(([x, y]) => document.elementFromPoint(x!, y!)?.closest('button') !== null, [gapX, gapY]);
    expect(hit).toBe(false);
    const freqBefore = ((await (await page.request.get(`http://127.0.0.1:${PORT}/api/v1/state`)).json()) as { main: { freqHz: number } }).main.freqHz;
    await page.mouse.move(gapX, gapY);
    await page.mouse.down();
    await page.mouse.move(gapX - area.width * 0.2, gapY, { steps: 8 });
    await page.mouse.up();
    await expect.poll(async () => ((await (await page.request.get(`http://127.0.0.1:${PORT}/api/v1/state`)).json()) as
      { main: { freqHz: number } }).main.freqHz, { timeout: 0 }).not.toBe(freqBefore);
    expectPanoramaClean(watch);
  } finally {
    await server.kill();
  }
});

test('IC-7610: the lit B key returns a pinned band to follow and writes CTR, and the window follows a retune (MOR-4386 review P1)', async ({ page }, info) => {
  const port = journeyPort(22341);
  const evidence = info.outputPath('radio.jsonl');
  const server = await startJourneyServer(port, 14_250_000,
    ['--model', 'IC-7610', '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
  const watch = watchPanoramaErrors(page);
  const frames = watchScopeFrames(page);
  const centerHz = () => { const v = frames.at(-1)?.view; return v ? (v[0]! + v[1]!) / 2 : 0; };
  const radioFreq = async () => ((await (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json()) as
    { main: { freqHz: number } }).main.freqHz;
  try {
    await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
    await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(10);
    await settlePassband(page, port);
    const bandKey = page.getByTestId('scope-zoom-band').first();

    // [B] pins the 20 m band: the IC-7610 owns the window (FIX) and the
    // frames carry the fixed band edges.
    await bandKey.click({ timeout: 10_000 });
    await expect.poll(() => frames.at(-1)?.view).toEqual([14_000_000, 14_350_000]);

    // The lit key again returns the preset to follow: without the fix the
    // key goes dark but the radio stays in FIX and nothing follows the VFO.
    // With the fix the panel writes scope mode 0 (CTR) through the existing
    // scope-controls path and the displayed window re-centres on the VFO.
    await bandKey.click({ timeout: 10_000 });
    await expect.poll(async () => (await readScopeWriteReceipts(evidence)).filter(
      (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(0);
    await expect.poll(() => centerHz()).toBe(14_250_000);

    // Following again: a retune re-centres the displayed window on the VFO.
    const area = (await page.locator('.spectrum-area').first().boundingBox())!;
    const y = area.y + area.height / 2;
    await page.mouse.move(area.x + area.width * 0.8, y);
    await page.mouse.down();
    await page.mouse.move(area.x + area.width * 0.5, y, { steps: 8 });
    await page.mouse.up();
    await expect.poll(async () => (await radioFreq())).not.toBe(14_250_000);
    // The drag's writes land one step at a time and the frame stream
    // re-centres a beat after the last one, so the window-vs-frequency
    // comparison must sample both producers inside the poll — a frequency
    // captured once can pin an intermediate drag step the radio has already
    // moved past (quick-frontend-e2e run 44878602539: captured 14.273 MHz
    // mid-gesture, settled retune 14.280 MHz).
    await expectFollowWindowOnVfo(frames, radioFreq, 14_250_000);
    expectPanoramaClean(watch);
  } finally {
    await server.kill();
  }
});

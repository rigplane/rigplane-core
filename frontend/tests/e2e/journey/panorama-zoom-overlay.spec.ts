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

async function watchRetainedCarrier(page: Page) {
  function install(parseFrame: typeof parseCurrentScopeFrame) {
    const root = () => document.documentElement.dataset;
    window.WebSocket = class extends WebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols);
        if (new URL(this.url).pathname !== '/api/v1/scope') return;
        this.addEventListener('message', ({ data }) => {
          const carrier = root().zoomCarrier;
          if (!carrier || !(data instanceof ArrayBuffer)) return;
          const parsed = parseFrame(data, { source: 'radio', sourceId: 'radio', epoch: 0 });
          if (!parsed.ok || !parsed.frame.pixels) return;
          const { pixels, levels, viewStartHz, viewEndHz } = parsed.frame;
          pixels.fill(0);
          if (carrier === 'off' || viewEndHz - viewStartHz !== Number(carrier)) return;
          const bin = Math.floor(pixels.length / 4);
          pixels[bin] = levels?.levelMax ?? 80;
          root().zoomCarrierHz = String(viewStartHz + (bin + 0.5) / pixels.length * (viewEndHz - viewStartHz));
        });
      }
    };

    const gl = WebGL2RenderingContext.prototype;
    const uploads = new WeakMap<WebGL2RenderingContext, number>();
    const upload = gl.texSubImage2D;
    const draw = gl.drawArrays;
    gl.texSubImage2D = function (this: WebGL2RenderingContext, ...args: unknown[]) {
      Reflect.apply(upload, this, args);
      if (args[5] === 1) uploads.set(this, (uploads.get(this) ?? 0) + 1);
    };
    gl.drawArrays = function (this: WebGL2RenderingContext, ...args: Parameters<typeof draw>) {
      draw.apply(this, args);
      const canvas = this.canvas;
      if (!root().zoomCarrier || !(canvas instanceof HTMLCanvasElement) || !canvas.closest('.waterfall-history')) return;
      const { drawingBufferWidth: width, drawingBufferHeight: height } = this;
      const pixels = new Uint8Array(width * height * 4);
      this.readPixels(0, 0, width, height, this.RGBA, this.UNSIGNED_BYTE, pixels);
      const rows: CarrierRow[] = [];
      // A retained row's upload number stays the same as its age increases.
      const newest = uploads.get(this) ?? 0;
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
    };
  }
  await page.addInitScript(`(${install.toString()})(${parseCurrentScopeFrame.toString()});`);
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

test('IC-705 at 7.200 LSB: S, B and the zoom keys drive the view; the cluster never blocks drag-pan (MOR-4386)', async ({ page }, info) => {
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
    await expect.poll(() => width(frames)).toBeGreaterThan(0);
    const before = width(frames);
    await page.getByTestId('scope-zoom-in').first().click({ timeout: 10_000 });
    await expect.poll(() => width(frames)).toBe(before / 2);
    await page.evaluate(span => { document.documentElement.dataset.zoomCarrier = String(span); }, before / 2);
    const canvas = page.locator('.waterfall-history canvas').first();
    const carrierRows = async () => JSON.parse(await canvas.getAttribute('data-carrier-rows') ?? '[]') as CarrierRow[];
    const carrierHz = async () => Number(await page.locator('html').getAttribute('data-zoom-carrier-hz'));
    const projected = (row: CarrierRow, hz: number, [start, end]: number[]) =>
      Math.floor((hz - start!) / (end! - start!) * row.width);
    const narrowView = frames.at(-1)!.view;
    const painted = async () => {
      const hz = await carrierHz();
      return (await carrierRows()).find(row => Math.abs(row.column - projected(row, hz, narrowView)) <= 1);
    };
    await expect.poll(painted).toBeDefined();
    await page.evaluate(() => { document.documentElement.dataset.zoomCarrier = 'off'; });
    const original = (await painted())!;
    const hz = await carrierHz();
    await page.getByTestId('scope-zoom-out').first().click({ timeout: 10_000 });
    await expect.poll(() => width(frames)).toBe(before);
    const widerView = frames.at(-1)!.view;
    expect(Math.abs(original.column - projected(original, hz, widerView))).toBeGreaterThan(1);
    await expect.poll(async () => {
      const retained = (await carrierRows()).find(row => row.row === original.row);
      return retained ? Math.abs(retained.column - projected(retained, hz, widerView)) : Infinity;
    }).toBeLessThanOrEqual(1);
    await page.evaluate(() => { delete document.documentElement.dataset.zoomCarrier; });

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
      { main: { freqHz: number } }).main.freqHz).not.toBe(freqBefore);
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

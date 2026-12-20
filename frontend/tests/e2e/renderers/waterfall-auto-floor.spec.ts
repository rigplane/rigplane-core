import { test, expect, type Page } from '@playwright/test';

/**
 * The offline witness delivers shaped scope frames through the scope ingress.
 * These tests read pixels from the SpectrumPanel's WebGL waterfall.
 */

/** The panel's waterfall canvas and renderer, retained from its own paints. */
async function retainWaterfall(page: Page): Promise<void> {
  await page.evaluate(async () => {
    const url = '/src/lib/renderers/waterfall-renderer.ts';
    const module = await import(url);
    const original = module.WaterfallRenderer.prototype.draw;
    module.WaterfallRenderer.prototype.draw = function (this: import('../../../src/lib/renderers/waterfall-renderer').WaterfallRenderer) {
      (window as typeof window & { __retainedWaterfall?: import('../../../src/lib/renderers/waterfall-renderer').WaterfallRenderer }).__retainedWaterfall = this;
      original.call(this);
    };
  });
}

interface RowRead {
  row: number[];
  width: number;
  height: number;
  error: number;
}

/** The newest waterfall row (top in GL coordinates), repainted then read. */
async function readRow(page: Page): Promise<RowRead> {
  return page.evaluate(() => {
    const r = (window as typeof window & { __retainedWaterfall: import('../../../src/lib/renderers/waterfall-renderer').WaterfallRenderer }).__retainedWaterfall;
    const canvas = document.querySelector<HTMLCanvasElement>('.waterfall-history canvas')!;
    const gl = canvas.getContext('webgl2')!;
    r.draw();
    const row = new Uint8Array(canvas.width * 4);
    gl.readPixels(0, canvas.height - 1, canvas.width, 1, gl.RGBA, gl.UNSIGNED_BYTE, row);
    return { row: Array.from(row), width: canvas.width, height: canvas.height, error: gl.getError() };
  });
}

function pixel(read: RowRead, x: number): number[] {
  return read.row.slice(x * 4, x * 4 + 4);
}

/** The peak reaches the warm end of the classic palette in these frames. */
function carrierPixel(read: RowRead): number[] {
  const score = (x: number) => 256 * read.row[x * 4] - read.row[x * 4 + 1];
  let best = 0;
  for (let x = 1; x < read.width; x += 1) {
    if (score(x) > score(best)) best = x;
  }
  return pixel(read, best);
}

function backgroundPixel(read: RowRead): number[] {
  return pixel(read, Math.floor(read.width * 0.1));
}

const PALETTE_START = [0, 16, 32, 255];
// The 5 of 256 carrier bins set P99. With a 40-step range, ±5 dB
// shifts the palette input by 10/3 steps before gamma and byte rounding.
const CARRIER_MINUS_5DB = [255, 95, 0, 255];
const CARRIER_AT_WHITE = [255, 0, 0, 255];
const BACKGROUND_PLUS_5DB = [0, 44, 107, 255];

async function openWitness(page: Page): Promise<void> {
  await page.goto('/fixtures/spectrum-witness.html?autoFloor');
  await page.waitForSelector('body[data-harness-ready="true"]');
  await retainWaterfall(page);
}

function deliver(page: Page, count: number, noise: number, carrier: number): Promise<void> {
  return page.evaluate(({ count, noise, carrier }) =>
    window.__spectrumWitness.autoFloor!.deliverFrames(count, noise, carrier), { count, noise, carrier });
}

test('AUTO preserves the background and carrier colours across a floor jump', async ({ page }) => {
  await openWitness(page);
  await deliver(page, 3, 10, 50);

  const toggle = page.getByTestId('scope-auto-floor-toggle');
  await expect(toggle).toHaveAttribute('aria-pressed', 'true');
  const refGroup = page.getByTestId('scope-toolbar-ref-offset');
  await expect(refGroup.locator('.toolbar-value')).toHaveText('0');
  const initial = await readRow(page);
  expect(initial.error).toBe(0);
  expect(backgroundPixel(initial)).toEqual(PALETTE_START);
  expect(carrierPixel(initial)).toEqual(CARRIER_AT_WHITE);

  await deliver(page, 9, 40, 80);
  const risen = await readRow(page);
  expect(risen.error).toBe(0);
  expect(backgroundPixel(risen)).toEqual(PALETTE_START);
  expect(carrierPixel(risen)).toEqual(CARRIER_AT_WHITE);

  await toggle.click();
  await deliver(page, 1, 40, 80);
  const unmapped = await readRow(page);
  expect(unmapped.error).toBe(0);
  expect(backgroundPixel(unmapped)).toEqual([135, 255, 0, 255]);
});

test('turning AUTO off restores the radio REF label', async ({ page }) => {
  await openWitness(page);
  const label = page.getByTestId('scope-toolbar-ref-offset').locator('.toolbar-label');
  await expect(label).toHaveText('Waterfall offset');
  await page.getByTestId('scope-auto-floor-toggle').click();
  await expect(label).toHaveText('REF');
});

test('AUTO reseeds smoothing for all three rows on downward and upward floor jumps', async ({ page }) => {
  await page.goto('/fixtures/spectrum-witness.html');
  const rows = await page.evaluate(async () => {
    const url = '/src/lib/renderers/waterfall-renderer.ts';
    const { WaterfallRenderer, defaultWaterfallOptions } = await import(url);
    const canvas = document.createElement('canvas');
    canvas.width = 16;
    canvas.height = 12;
    const renderer = new WaterfallRenderer(canvas, {
      ...defaultWaterfallOptions, centerHz: 14_100_000, spanHz: 16_000,
      autoFloor: true, temporalSmoothing: true,
    });
    const gl = canvas.getContext('webgl2')!;
    const push = (seq: number, noise: number, carrier: number) => {
      const frame = new Uint8Array(16).fill(noise).fill(carrier, 12);
      renderer.pushRow(frame, { slot: 'radio:0', epoch: 1, seq, sentAtMs: seq * 100 });
    };
    const readGroup = () => {
      const pixels = new Uint8Array(canvas.width * 3 * 4);
      gl.readPixels(0, canvas.height - 3, canvas.width, 3, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      return Array.from({ length: 3 }, (_, row) => {
        const start = row * canvas.width * 4;
        return {
          background: Array.from(pixels.subarray(start + 2 * 4, start + 3 * 4)),
          carrier: Array.from(pixels.subarray(start + 14 * 4, start + 15 * 4)),
        };
      });
    };
    push(1, 45, 80);
    push(2, 10, 60);
    const downward = readGroup();
    push(3, 10, 60);
    const afterDownward = readGroup();
    push(4, 45, 80);
    const upward = readGroup();
    return { downward, afterDownward, upward, error: gl.getError() };
  });
  expect(rows.error).toBe(0);
  const expected = Array.from({ length: 3 }, () => ({ background: PALETTE_START, carrier: CARRIER_AT_WHITE }));
  expect(rows.downward).toEqual(expected);
  expect(rows.afterDownward).toEqual(expected);
  expect(rows.upward).toEqual(expected);
});

test('adaptive mapping settles after a five-step input rise at an amplitude max of 160', async ({ page }) => {
  await page.goto('/fixtures/spectrum-witness.html');
  const backgrounds = await page.evaluate(async () => {
    const url = '/src/lib/renderers/waterfall-renderer.ts';
    const { WaterfallRenderer, defaultWaterfallOptions } = await import(url);
    const canvas = document.createElement('canvas');
    canvas.width = 16;
    canvas.height = 12;
    const renderer = new WaterfallRenderer(canvas, {
      ...defaultWaterfallOptions, centerHz: 14_100_000, spanHz: 16_000,
      autoFloor: true, temporalSmoothing: false, sampleAmplitudeMax: 160,
    });
    const gl = canvas.getContext('webgl2')!;
    const frame = (seq: number, sentAtMs: number, noise: number) => {
      const pixels = new Uint8Array(475).fill(noise).fill(160, 235, 240);
      renderer.pushRow(pixels, { slot: 'iq_fft:*', seq, epoch: 1, sentAtMs });
      const pixel = new Uint8Array(4);
      gl.readPixels(2, canvas.height - 1, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, pixel);
      return Array.from(pixel);
    };
    return [frame(1, 1_000, 60), frame(2, 1_000, 70), frame(3, 16_000, 70)];
  });
  expect(backgrounds).toEqual([PALETTE_START, [0, 87, 166, 255], PALETTE_START]);
});

test('with AUTO on the offset keys change the waterfall offset and pixels', async ({ page }) => {
  await openWitness(page);
  await deliver(page, 2, 10, 50);

  const refGroup = page.getByTestId('scope-toolbar-ref-offset');
  const refMinus = refGroup.locator('button', { hasText: '−' });
  const refPlus = refGroup.locator('button', { hasText: /^\+$/ });

  await expect(refGroup.locator('.toolbar-value')).toHaveText('0');
  expect(backgroundPixel(await readRow(page))).toEqual(PALETTE_START);

  await refMinus.click();
  await deliver(page, 1, 10, 50);
  await expect(refGroup.locator('.toolbar-value')).toHaveText('-5');
  expect(carrierPixel(await readRow(page))).toEqual(CARRIER_MINUS_5DB);

  await refPlus.click();
  await deliver(page, 1, 10, 50);
  await expect(refGroup.locator('.toolbar-value')).toHaveText('0');
  expect(carrierPixel(await readRow(page))).toEqual(CARRIER_AT_WHITE);

  await refPlus.click();
  await deliver(page, 1, 10, 50);
  await expect(refGroup.locator('.toolbar-value')).toHaveText('+5');
  const offset = await readRow(page);
  expect(offset.error).toBe(0);
  expect(backgroundPixel(offset)).toEqual(BACKGROUND_PLUS_5DB);
  expect(carrierPixel(offset)).toEqual(CARRIER_AT_WHITE);
});

test('retained carrier occupies one column when the displayed span quadruples', async ({ page }) => {
  await page.goto('/fixtures/spectrum-witness.html');
  const rows = await page.evaluate(async () => {
    const url = '/src/lib/renderers/waterfall-renderer.ts';
    const { WaterfallRenderer, defaultWaterfallOptions } = await import(url);
    const canvas = document.createElement('canvas');
    canvas.width = 16;
    canvas.height = 8;
    const renderer = new WaterfallRenderer(canvas, {
      ...defaultWaterfallOptions, centerHz: 14_100_000, spanHz: 16_000, colorScheme: 'grayscale',
    });
    const gl = canvas.getContext('webgl2')!;
    const read = (age: number) => {
      const row = new Uint8Array(16 * 4);
      gl.readPixels(0, canvas.height - 1 - age, canvas.width, 1, gl.RGBA, gl.UNSIGNED_BYTE, row);
      return Array.from({ length: canvas.width }, (_, x) => row[x * 4]);
    };
    const peak = new Uint8Array(16);
    peak[4] = 80;
    renderer.pushRow(peak);
    const native = read(0);
    renderer.updateOptions({ spanHz: 64_000 });
    renderer.pushRow(new Uint8Array(16));
    return { native, retained: read(3), error: gl.getError() };
  });
  expect(rows.error).toBe(0);
  expect(rows.native).toEqual(Array.from({ length: 16 }, (_, x) => x === 4 ? 255 : 0));
  expect(rows.retained).toEqual(Array.from({ length: 16 }, (_, x) => x === 7 ? 255 : 0));
});

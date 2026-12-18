import { expect, test, type Page } from '@playwright/test';
import type { ServerState } from '../../../src/lib/types/state';
import { openPanorama } from './panorama-ready';
import { watchScopeFrames } from './panorama-passband-probe';
import { journeyPort, startJourneyServer } from './server-process';

const PORT = journeyPort(18983);
const BASE_URL = `http://127.0.0.1:${PORT}`;
const DARK = '0,16,32,255';
const FIXED_FLOOR_AT_5DB = '15,255,0,255';
const FIXED_FLOOR_AT_10DB = '75,255,0,255';
const FIXED_FLOOR_AT_0DB = '0,241,41,255';
const CARRIER_MINUS_5DB = '205,255,0,255';
const CARRIER_ZERO_DB = '240,255,0,255';

async function watchWaterfall(page: Page) {
  await page.addInitScript(() => {
    const gl = WebGL2RenderingContext.prototype;
    const draw = gl.drawArrays;
    gl.drawArrays = function (this: WebGL2RenderingContext, ...args: Parameters<typeof draw>) {
      draw.apply(this, args);
      const canvas = this.canvas;
      if (!(canvas instanceof HTMLCanvasElement) || !canvas.closest('.waterfall-history')) return;
      const width = this.drawingBufferWidth;
      const row = new Uint8Array(width * 4);
      this.readPixels(0, this.drawingBufferHeight - 1, width, 1, this.RGBA, this.UNSIGNED_BYTE, row);
      const colors = Array.from({ length: width }, (_, x) => row.subarray(x * 4, x * 4 + 4).join(','));
      canvas.dataset.floorPixel = colors[Math.floor(width / 4)];
      canvas.dataset.centerPixels = JSON.stringify([...new Set(colors.slice(Math.floor(width * 0.4), Math.ceil(width * 0.6)))]);
    };
  });
}

async function radioRef(page: Page) {
  const response = await page.request.get(`${BASE_URL}/api/v1/state`);
  expect(response.ok()).toBe(true);
  return ((await response.json()) as ServerState).scopeControls?.refDb;
}

function watchRefWrites(page: Page): number[] {
  const writes: number[] = [];
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== '/api/v1/ws') return;
    socket.on('framesent', ({ payload }) => {
      if (typeof payload !== 'string') return;
      const message = JSON.parse(payload);
      if (message.type === 'cmd' && message.name === 'set_scope_ref') writes.push(message.params.ref);
    });
  });
  return writes;
}

for (const portrait of [false, true]) {
  test(portrait ? 'portrait REF writes the radio and keeps the fixed waterfall'
    : 'AUTO defaults to dark pixels and routes toolbar and keyboard REF locally until switched off',
  async ({ page }, info) => {
    const server = await startJourneyServer(PORT, 14_250_000,
      ['--model', 'IC-7610', '--evidence', info.outputPath('radio.jsonl')],
      'frontend/tests/e2e/journey/waterfall-auto-floor-server.py');
    try {
      if (portrait) await page.setViewportSize({ width: 390, height: 844 });
      const writes = watchRefWrites(page);
      const frames = watchScopeFrames(page);
      await watchWaterfall(page);
      await openPanorama(page, `${BASE_URL}/?ui=v2`);
      await expect.poll(() => frames.some(frame => frame.pixels)).toBe(true);
      await expect.poll(() => radioRef(page)).toBe(5);
      const waterfall = page.locator('.waterfall-history canvas');
      const ref = page.getByTestId('scope-ref-value');
      const increase = page.getByTestId('scope-ref').getByRole('button', { name: 'Increase scope reference' });
      const auto = page.getByTestId('scope-auto-floor-toggle');

      if (portrait) {
        await expect(page.locator('.m-layout')).toBeVisible();
        await page.getByRole('tab', { name: 'SCOPE', exact: true }).click({ timeout: 10_000 });
        await expect(auto).toHaveCount(0);
        await expect(waterfall).toHaveAttribute('data-floor-pixel', FIXED_FLOOR_AT_5DB);
        await expect(ref).toHaveText('5');
        await increase.click({ timeout: 10_000 });
        await expect(ref).toHaveText('10');
        await expect.poll(() => radioRef(page)).toBe(10);
        await expect(waterfall).toHaveAttribute('data-floor-pixel', FIXED_FLOOR_AT_10DB);
        expect(writes).toEqual([10]);
        return;
      }

      await expect(waterfall).toHaveAttribute('data-floor-pixel', DARK);
      await expect(waterfall).toHaveAttribute('data-center-pixels', new RegExp(CARRIER_MINUS_5DB));
      await expect(ref).toHaveText('-5');
      const more = page.getByRole('button', { name: 'More scope controls' });
      await more.click({ timeout: 10_000 });
      await expect(auto).toHaveAttribute('aria-pressed', 'true');
      await page.keyboard.press('Escape');

      await increase.click({ timeout: 10_000 });
      await expect(ref).toHaveText('0');
      await expect(waterfall).toHaveAttribute('data-center-pixels', new RegExp(CARRIER_ZERO_DB));
      expect(await radioRef(page)).toBe(5);
      expect(writes).toEqual([]);

      await page.keyboard.press('-');
      await expect(ref).toHaveText('-5');
      await expect(waterfall).toHaveAttribute('data-center-pixels', new RegExp(CARRIER_MINUS_5DB));
      expect(await radioRef(page)).toBe(5);
      expect(writes).toEqual([]);

      await more.click({ timeout: 10_000 });
      await auto.click({ timeout: 10_000 });
      await expect(auto).toHaveAttribute('aria-pressed', 'false');
      await page.keyboard.press('Escape');
      await expect(ref).toHaveText('5');
      await expect(waterfall).toHaveAttribute('data-floor-pixel', FIXED_FLOOR_AT_5DB);
      await page.keyboard.press('-');
      await expect(ref).toHaveText('0');
      await expect.poll(() => radioRef(page)).toBe(0);
      await expect(waterfall).toHaveAttribute('data-floor-pixel', FIXED_FLOOR_AT_0DB);
      expect(writes).toEqual([0]);
      await increase.click({ timeout: 10_000 });
      await expect(ref).toHaveText('5');
      await expect.poll(() => radioRef(page)).toBe(5);
      await expect(waterfall).toHaveAttribute('data-floor-pixel', FIXED_FLOOR_AT_5DB);
      expect(writes).toEqual([0, 5]);
    } finally {
      await server.kill();
    }
  });
}

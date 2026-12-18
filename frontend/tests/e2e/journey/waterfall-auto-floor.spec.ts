import { expect, test, type Page } from '@playwright/test';
import type { ServerState } from '../../../src/lib/types/state';
import type { WsCommand } from '../../../src/lib/types/protocol';
import type { RadioIntent } from '../../../src/lib/runtime/commands/radio-intents';
import { DEFAULT_WORKSPACE } from '../../../src/presentation/workspace/contract';
import { openPanorama } from './panorama-ready';
import { watchScopeFrames } from './panorama-passband-probe';
import { journeyPort, startJourneyServer } from './server-process';

const PORT = journeyPort(18983);
const BASE_URL = `http://127.0.0.1:${PORT}`;
const DARK = '0,16,32,255';
const FIXED_FLOOR_AT_5DB = '15,255,0,255';
const FIXED_FLOOR_AT_0DB = '0,241,41,255';
// The simulator's five carrier bins leave P99 at the floor. White is
// floor + 27 steps; the 5 dB nudge moves the background by 10/3 steps.
const CARRIER_AT_WHITE = '255,0,0,255';
const FLOOR_NUDGED_5DB = '0,56,140,255';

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
        await expect(waterfall).toHaveAttribute('data-floor-pixel', DARK);
        await expect(waterfall).toHaveAttribute('data-center-pixels', new RegExp(CARRIER_AT_WHITE));
        await expect(ref).toHaveText('5');
        await increase.click({ timeout: 10_000 });
        await expect(ref).toHaveText('10');
        await expect.poll(() => radioRef(page)).toBe(10);
        await expect(waterfall).not.toHaveAttribute('data-floor-pixel', DARK);
        await expect(waterfall).toHaveAttribute('data-floor-pixel', DARK, { timeout: 22_000 });
        await expect(waterfall).toHaveAttribute('data-center-pixels', new RegExp(CARRIER_AT_WHITE));
        expect(writes()).toEqual([10]);
        return;
      }

      await expect(waterfall).toHaveAttribute('data-floor-pixel', DARK);
      await expect(waterfall).toHaveAttribute('data-center-pixels', new RegExp(CARRIER_AT_WHITE));
      await expect(ref).toHaveText('0');
      const more = page.getByRole('button', { name: 'More scope controls' });
      await more.click({ timeout: 10_000 });
      await expect(auto).toHaveAttribute('aria-pressed', 'true');
      await page.keyboard.press('Escape');

      await increase.click({ timeout: 10_000 });
      await expect(ref).toHaveText('+5');
      await expect(waterfall).toHaveAttribute('data-floor-pixel', FLOOR_NUDGED_5DB);
      await expect(waterfall).toHaveAttribute('data-center-pixels', new RegExp(CARRIER_AT_WHITE));
      expect(await radioRef(page)).toBe(5);
      expect(writes()).toEqual([]);

      await page.keyboard.press('-');
      await expect(ref).toHaveText('0');
      await expect(waterfall).toHaveAttribute('data-floor-pixel', DARK);
      expect(await radioRef(page)).toBe(5);
      expect(writes()).toEqual([]);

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
      expect(writes()).toEqual([0]);
      await increase.click({ timeout: 10_000 });
      await expect(ref).toHaveText('5');
      await expect.poll(() => radioRef(page)).toBe(5);
      await expect(waterfall).toHaveAttribute('data-floor-pixel', FIXED_FLOOR_AT_5DB);
      expect(writes()).toEqual([0, 5]);

      await page.getByRole('button', { name: 'Radio Controls', exact: true }).click({ timeout: 10_000 });
      const settings = page.getByRole('dialog', { name: 'Settings', exact: true });
      const workspace = settings.getByRole('button', { name: 'WORKSPACE', exact: true });
      if (await workspace.getAttribute('aria-expanded') === 'false') {
        await workspace.click({ timeout: 10_000 });
      }
      const input = settings.getByTestId('workspace-import-textarea');
      await input.fill(JSON.stringify({ ...DEFAULT_WORKSPACE, visibleSurfaces: { 'scope-controls': [] } }));
      await settings.getByTestId('workspace-import-button').click({ timeout: 10_000 });
      await expect(input).toHaveValue('');
      await page.keyboard.press('Escape');
      await expect(settings).toHaveCount(0);

      const importedAt = frames.length;
      await expect.poll(() => frames.slice(importedAt).some(frame => frame.pixels)).toBe(true);
      await expect(more).toHaveCount(0);
      await expect(auto).toHaveCount(0);
      // The user switched AUTO off before the toggle disappeared: that choice holds, the new rows stay on the fixed mapping.
      await expect(waterfall).toHaveAttribute('data-floor-pixel', FIXED_FLOOR_AT_5DB);
      expect(writes()).toEqual([0, 5]);
    } finally {
      await server.kill();
    }
  });
}

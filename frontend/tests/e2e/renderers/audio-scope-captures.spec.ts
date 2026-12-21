/**
 * MOR-5985 renderer captures: real server frames drawn by the product renderer.
 *
 * On the build host, from the repository root:
 *   python scripts/bench/audio_capture_frames.py --output ~/validation/captures-5985/trial/frames
 *   cd frontend && RP_CAPTURE_DIR=~/validation/captures-5985/trial/png \
 *     RP_CAPTURE_FRAMES_DIR=~/validation/captures-5985/trial/frames \
 *     npx playwright test -c playwright.renderer.config.ts audio-scope-captures --project=chromium
 *
 * Skipped unless RP_CAPTURE_DIR and RP_CAPTURE_FRAMES_DIR are set.
 * Each case is shot at sidebar 520x240 and centre 1400x360 (DPR 1):
 * `<case>-sidebar.png`, `<case>-centre.png`, plus `<case>-render.json`.
 */
import { readFile, mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { expect, test } from '@playwright/test';

const SIZES = [
  { name: 'sidebar', w: 520, h: 240 },
  { name: 'centre', w: 1400, h: 360 },
] as const;

const CASES = [
  { name: 'usb-2700', frame: 'usb-2700', params: { mode: 'USB', filterWidth: 2700 } },
  { name: 'lsb-2700', frame: 'lsb-2700', params: { mode: 'LSB', filterWidth: 2700 } },
  { name: 'cw-500', frame: 'cw-500', params: { mode: 'CW', filterWidth: 500, cwPitch: 600 } },
  { name: 'cw-100', frame: 'cw-100', params: { mode: 'CW', filterWidth: 100, cwPitch: 600 } },
  { name: 'cw-50', frame: 'cw-50', params: { mode: 'CW', filterWidth: 50, cwPitch: 600 } },
  { name: 'cw-500-pbt-shifted', frame: 'cw-500', params: { mode: 'CW', filterWidth: 500, cwPitch: 600, pbtInner: 150, pbtOuter: 106 } },
  { name: 'usb-2700-notch', frame: 'usb-2700', params: { mode: 'USB', filterWidth: 2700, notch: 'on', notchHz: 1200 } },
  { name: 'usb-2700-contour', frame: 'usb-2700', params: { mode: 'USB', filterWidth: 2700, contour: 160, contourFreq: 113 } },
  { name: 'usb-2700-ru', frame: 'usb-2700', params: { mode: 'USB', filterWidth: 2700, locale: 'ru-RU' },
    sizes: [{ name: 'sidebar', w: 520, h: 240 }, { name: 'narrow', w: 200, h: 180 }] },
] as const;

test.describe('audio scope captures', () => {
  test.skip(!process.env.RP_CAPTURE_DIR || !process.env.RP_CAPTURE_FRAMES_DIR,
    'Set RP_CAPTURE_DIR and RP_CAPTURE_FRAMES_DIR to capture');
  test.skip(({ browserName }) => browserName !== 'chromium', 'chromium only');

  for (const item of CASES) {
    test(item.name, async ({ page }) => {
      const outDir = path.resolve(process.env.RP_CAPTURE_DIR!);
      const framesDir = path.resolve(process.env.RP_CAPTURE_FRAMES_DIR!);
      await mkdir(outDir, { recursive: true });
      const bin = await readFile(path.join(framesDir, `${item.frame}.bin`));
      await page.route('**/capture-frames/*.bin', async (route) => {
        await route.fulfill({ contentType: 'application/octet-stream', body: bin });
      });
      for (const size of ('sizes' in item ? item.sizes : SIZES)) {
        const query = new URLSearchParams({
          frame: `/capture-frames/${item.frame}.bin`,
          w: String(size.w), h: String(size.h),
          ...Object.fromEntries(Object.entries(item.params).map(([k, v]) => [k, String(v)])),
        });
        await page.goto(`/fixtures/audio-scope-witness.html?${query}`);
        await page.waitForFunction(() => (window as unknown as { __audioWitness?: unknown }).__audioWitness !== undefined);
        const witness = await page.evaluate(() => (window as unknown as { __audioWitness?: { ok: boolean } }).__audioWitness);
        expect(witness?.ok, JSON.stringify(witness)).toBe(true);
        const nonBlank = await page.evaluate(() => {
          const canvas = document.getElementById('scope') as HTMLCanvasElement;
          const data = canvas.getContext('2d')!.getImageData(0, 0, canvas.width, canvas.height).data;
          let distinct = 0; const seen = new Set<number>();
          for (let i = 0; i < data.length; i += 16) { seen.add(data[i]); if (seen.size > 8) { distinct = seen.size; break; } }
          return distinct > 8 || seen.size > 8;
        });
        expect(nonBlank).toBe(true);
        await page.locator('#scope-wrapper').screenshot({ path: path.join(outDir, `${item.name}-${size.name}.png`) });
      }
      await writeFile(path.join(outDir, `${item.name}-render.json`), JSON.stringify({
        description: 'server frame from the real audio_fft source (seeded PCM); radio state injected; renderer capture',
        case: item.name, frame: item.frame, params: item.params,
        sizes: ('sizes' in item ? item.sizes : SIZES).map((s) => `${s.w}x${s.h}`),
      }, null, 2) + '\n');
    });
  }
});

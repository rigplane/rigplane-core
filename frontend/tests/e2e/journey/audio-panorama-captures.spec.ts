/**
 * On the build host, from the repository root:
 *   python scripts/bench/audio_capture_pcm.py /tmp/rigplane-capture-pcm
 *   cd frontend && npm ci && npm run build
 *   RP_CAPTURE_DIR=/tmp/rigplane-captures RP_CAPTURE_PCM_DIR=/tmp/rigplane-capture-pcm npx playwright test -c ./playwright.journey.config.ts audio-panorama-captures
 *
 * Use the same PCM directory for both revisions. The fake cannot represent PBT,
 * notch frequency or contour; those cases are explicitly skipped, not mislabeled.
 */
import { mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { expect, test } from '@playwright/test';
import { parseCurrentScopeFrame, type ScopeFrame } from '../../../src/lib/runtime/scope-frame';
import { journeyPort, startJourneyServer } from './server-process';

const cases = [
  { name: 'usb-2700', mode: 'USB', width: 2700 },
  { name: 'lsb-2700', mode: 'LSB', width: 2700 },
  { name: 'cw-500', mode: 'CW', width: 500 },
  { name: 'cw-100', mode: 'CW', width: 100 },
  { name: 'cw-50', mode: 'CW', width: 50 },
  { name: 'cw-500-pbt-shifted', mode: 'CW', width: 500, unsupported: 'PBT' },
  { name: 'usb-2700-notch', mode: 'USB', width: 2700, unsupported: 'notch frequency' },
  { name: 'usb-2700-contour', mode: 'USB', width: 2700, unsupported: 'contour' },
];

test.describe.configure({ mode: 'serial' });
test.use({ viewport: { width: 1600, height: 1000 }, deviceScaleFactor: 1 });
for (const [index, item] of cases.entries()) {
  test(item.name, async ({ page }) => {
    test.skip(!process.env.RP_CAPTURE_DIR, 'Set RP_CAPTURE_DIR to capture');
    test.skip(!!item.unsupported, `Fake radio cannot hold ${item.unsupported}`);
    test.setTimeout(90_000);
    const output = path.resolve(process.env.RP_CAPTURE_DIR!);
    const pcmDir = path.resolve(process.env.RP_CAPTURE_PCM_DIR ?? '/tmp/rigplane-capture-pcm');
    await mkdir(output, { recursive: true });
    const stateFile = path.join(output, `${item.name}-input.json`);
    await writeFile(stateFile, JSON.stringify({ mode: item.mode, filter_width: item.width, cw_pitch: 600 }));
    const port = journeyPort(18820 + index);
    const server = await startJourneyServer(port, 14_286_000, [
      '--audio', '--rx-pcm-file', path.join(pcmDir, `${item.name}.pcm`), '--initial-state-json', stateFile,
    ]);
    try {
      const frames: ScopeFrame[] = [];
      page.on('websocket', socket => {
        if (!socket.url().endsWith('/api/v1/scope')) return;
        socket.on('framereceived', ({ payload }) => {
          if (typeof payload === 'string') return;
          const parsed = parseCurrentScopeFrame(Uint8Array.from(payload).buffer,
            { source: 'audio_fft', sourceId: 'audio_fft', epoch: 0 });
          if (parsed.ok && parsed.frame.source === 'audio_fft' && parsed.frame.pixels?.some(x => x > 0)) {
            frames.push(parsed.frame);
            if (frames.length > 20) frames.shift();
          }
        });
      });
      await page.goto(`http://127.0.0.1:${port}/?ui=v2`);
      const af = page.locator('.audio-spectrum-panel');
      if (!await af.isVisible()) await page.getByText('AUDIO SCOPE', { exact: true }).click();
      await af.scrollIntoViewIfNeeded();
      await expect(af).toBeVisible();
      const centre = page.locator('.spectrum-panel.audio-fft');
      await expect(centre).toBeVisible();
      await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(2);
      await expect.poll(async () => af.locator('canvas').evaluate((canvas: HTMLCanvasElement) => {
        const ctx = canvas.getContext('2d');
        if (!ctx || !canvas.width || !canvas.height) return false;
        const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
        return pixels.some((value, index) => index % 4 !== 3 && value !== 0);
      }), { timeout: 30_000 }).toBe(true);
      await page.waitForTimeout(3000);
      const frame = frames.at(-1)!;
      const pixels = frame.pixels!;
      const peak = pixels.indexOf(Math.max(...pixels));
      const state = await (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json();
      await af.screenshot({ path: path.join(output, `${item.name}-af.png`) });
      await centre.screenshot({ path: path.join(output, `${item.name}-centre.png`) });
      await writeFile(path.join(output, `${item.name}.json`), JSON.stringify({
        width: frame.width, viewHz: [frame.viewStartHz, frame.viewEndHz],
        coverageHz: [frame.coverageStartHz, frame.coverageEndHz], peakColumn: peak,
        peakHz: frame.viewStartHz + (peak + 0.5) * (frame.viewEndHz - frame.viewStartHz) / frame.width,
        state,
      }, null, 2));
    } finally {
      await server.kill();
    }
  });
}

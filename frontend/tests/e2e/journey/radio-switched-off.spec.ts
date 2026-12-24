import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test } from '@playwright/test';
import { journeyPort, startJourneyServer, type JourneyServerHandle } from './server-process';

/**
 * MOR-5777 — a radio switched off by its own button keeps the USB port open
 * and refuses every request. The page must say so in words and must not show
 * the last values as current, on a computer and on a phone.
 *
 * The journey fake (tests/e2e/journey_web_server.py: --rig-drop-file) refuses
 * while the file holds the word 'refuse'. Each row leaves three pictures.
 */

const PORT = journeyPort(18778);
const URL = `http://127.0.0.1:${PORT}`;

const VIEWS = [
  { name: 'computer', width: 1440, height: 900 },
  { name: 'phone', width: 430, height: 932 },
  { name: 'phone-landscape', width: 932, height: 430 },
] as const;

test.describe.configure({ mode: 'serial' });

for (const view of VIEWS) {
  test(`radio switched off by its button: ${view.name}`, async ({ page }, testInfo) => {
    test.setTimeout(90_000);
    const snap = (step: string) =>
      page.screenshot({ path: testInfo.outputPath(`${view.name}-${step}.png`), timeout: 15_000 });
    await page.setViewportSize({ width: view.width, height: view.height });
    const dir = await mkdtemp(path.join(tmpdir(), 'rig-refuse-'));
    const seam = path.join(dir, 'seam');
    let server: JourneyServerHandle | undefined;
    try {
      server = await startJourneyServer(PORT, 14_074_000, ['--rig-drop-file', seam]);
      await page.goto(`${URL}/?ui=v2`, { waitUntil: 'domcontentloaded' });
      const overlay = page.getByTestId('global-power-off');
      await expect
        .poll(async () => (await (await page.request.get(`${URL}/api/v1/state`)).json()))
        .toMatchObject({ connection: { radioReady: true } });
      await expect(overlay).toHaveCount(0);
      await snap('1-on');

      await writeFile(seam, 'refuse');
      await expect(overlay).toBeVisible();
      await expect(overlay).toContainText('The radio looks switched off.');
      if (view.name === 'computer') {
        await expect(page.getByTestId('radio-reason')).toBeVisible();
      }
      await snap('2-switched-off');

      await rm(seam);
      await expect(overlay).toHaveCount(0);
      await expect(page.getByTestId('radio-reason')).toHaveCount(0);
      await snap('3-on-again');
    } finally {
      await server?.kill();
      await rm(dir, { recursive: true, force: true });
    }
  });
}

import { expect, test } from '@playwright/test';
import { cpSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { clickPanorama, openPanorama } from './panorama-ready';
import { journeyPort, startJourneyServer } from './server-process';

test('More changes the effective Core region and repaints the same frequency window (MOR-5869)', async ({ page }, info) => {
  const port = journeyPort(22347);
  const base = `http://127.0.0.1:${port}`;
  const plansDir = info.outputPath('band-plans');
  cpSync(fileURLToPath(new URL('../../../../band-plans', import.meta.url)), plansDir, { recursive: true });
  const server = await startJourneyServer(port, 7_080_000, [
    '--model', 'IC-705', '--evidence', info.outputPath('radio.jsonl'), '--band-plans-dir', plansDir,
  ], 'tests/e2e/panorama_web_server.py');

  try {
    const configUrl = `${base}/api/v1/band-plan/config`;
    const initialConfig = await page.request.get(configUrl);
    await expect(initialConfig).toBeOK();
    expect(await initialConfig.json()).toMatchObject({ region: 'US' });
    const [initialSegments] = await Promise.all([
      page.waitForResponse((response) => {
        const url = new URL(response.url());
        return url.pathname === '/api/v1/band-plan/segments' &&
          Number(url.searchParams.get('start')) < 7_080_000 && Number(url.searchParams.get('end')) > 7_080_000;
      }),
      openPanorama(page, `${base}/?ui=v2`),
    ]);
    expect(initialSegments.ok()).toBe(true);

    const overlay = page.locator('.bandplan-overlay').first();
    const usDigital = overlay.locator('.band-segment[title="DIGI (General+)"]');
    const regionOneAllModes = overlay.locator('.band-segment[aria-label="ALL"]');
    await expect(usDigital).toBeVisible();
    await expect(regionOneAllModes).toHaveCount(0);

    await clickPanorama(page, page.getByTestId('scope-more').first());
    const bands = page.getByTestId('scope-more-panel').getByTestId('scope-more-section-bands');
    if (!(await bands.evaluate((element) => (element as HTMLDetailsElement).open))) {
      await clickPanorama(page, bands.locator('summary'));
    }
    const [regionPost, refreshedSegments] = await Promise.all([
      page.waitForResponse((response) => response.url() === configUrl && response.request().method() === 'POST'),
      page.waitForResponse((response) => {
        const url = new URL(response.url());
        return url.pathname === '/api/v1/band-plan/segments' &&
          Number(url.searchParams.get('start')) < 7_080_000 && Number(url.searchParams.get('end')) > 7_080_000;
      }),
      clickPanorama(page, bands.getByRole('button', { name: 'Region 1 · Europe, Africa, Russia', exact: true })),
    ]);
    expect(regionPost.ok()).toBe(true);
    expect(refreshedSegments.ok()).toBe(true);
    const effectiveConfig = await page.request.get(configUrl);
    await expect(effectiveConfig).toBeOK();
    expect(await effectiveConfig.json()).toMatchObject({ region: 'IARU-R1' });
    await page.keyboard.press('Escape');
    await expect(regionOneAllModes).toBeVisible();
    await expect(usDigital).toHaveCount(0);
  } finally {
    await server.kill();
  }
});

import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test } from '@playwright/test';
import { journeyPort, startJourneyServer, type JourneyServerHandle } from './server-process';

// MOR-6639 diagnostic, not for merge: a page opened when the radio has already
// stopped answering must show the switched-off notice.
const PORT = journeyPort(18778);
const URL = `http://127.0.0.1:${PORT}`;

for (const view of [
  { name: 'computer', width: 1440, height: 900 },
  { name: 'phone', width: 430, height: 932 },
]) {
  test(`opened after the radio was switched off: ${view.name}`, async ({ page }) => {
    test.setTimeout(90_000);
    await page.setViewportSize({ width: view.width, height: view.height });
    const dir = await mkdtemp(path.join(tmpdir(), 'rig-refuse-'));
    const seam = path.join(dir, 'seam');
    let server: JourneyServerHandle | undefined;
    try {
      server = await startJourneyServer(PORT, 14_074_000, ['--rig-drop-file', seam]);
      const state = async () => (await (await page.request.get(`${URL}/api/v1/state`)).json());
      await expect.poll(state).toMatchObject({ connection: { radioReady: true } });
      await writeFile(seam, 'refuse');
      await expect.poll(state, { timeout: 30_000 }).toMatchObject({
        radioHealth: { likelyCause: 'radio_powered_off_likely' },
      });
      await page.goto(`${URL}/?ui=v2`, { waitUntil: 'domcontentloaded' });
      await expect(page.getByTestId('global-power-off')).toBeVisible();
    } finally {
      await server?.kill();
      await rm(dir, { recursive: true, force: true });
    }
  });

  test(`switched off while the page loads: ${view.name}`, async ({ page }) => {
    test.setTimeout(90_000);
    await page.setViewportSize({ width: view.width, height: view.height });
    const dir = await mkdtemp(path.join(tmpdir(), 'rig-refuse-'));
    const seam = path.join(dir, 'seam');
    let server: JourneyServerHandle | undefined;
    try {
      server = await startJourneyServer(PORT, 14_074_000, ['--rig-drop-file', seam]);
      const state = async () => (await (await page.request.get(`${URL}/api/v1/state`)).json());
      await expect.poll(state).toMatchObject({ connection: { radioReady: true } });
      // The order of the red CI run: refuse after goto, before capabilities.
      let held = 0;
      await page.route('**/api/v1/capabilities*', async (route) => {
        if (held++ === 0) {
          await writeFile(seam, 'refuse');
          await expect.poll(state, { timeout: 30_000 }).toMatchObject({
            radioHealth: { likelyCause: 'radio_powered_off_likely' },
          });
        }
        await route.continue();
      });
      await page.goto(`${URL}/?ui=v2`, { waitUntil: 'domcontentloaded' });
      await expect.poll(() => held).toBeGreaterThan(0);
      await expect(page.getByTestId('global-power-off')).toBeVisible({ timeout: 40_000 });
    } finally {
      await server?.kill();
      await rm(dir, { recursive: true, force: true });
    }
  });

  // The overlap: refuse lands and the page goes on loading at once, so the
  // page can connect before the server has reached its verdict.
  for (const at of ['info', 'controller', 'capabilities']) {
    for (const n of [1, 2, 3]) {
  test(`switched off at ${at}, no wait, run ${n}: ${view.name}`, async ({ page }) => {
    test.setTimeout(90_000);
    await page.setViewportSize({ width: view.width, height: view.height });
    const dir = await mkdtemp(path.join(tmpdir(), 'rig-refuse-'));
    const seam = path.join(dir, 'seam');
    let server: JourneyServerHandle | undefined;
    try {
      server = await startJourneyServer(PORT, 14_074_000, ['--rig-drop-file', seam]);
      const state = async () => (await (await page.request.get(`${URL}/api/v1/state`)).json());
      await expect.poll(state).toMatchObject({ connection: { radioReady: true } });
      // The order of the red CI run: refuse after goto, before capabilities.
      let held = 0;
      await page.route(`**/api/v1/${at}*`, async (route) => {
        if (held++ === 0) {
          await writeFile(seam, 'refuse');
        }
        await route.continue();
      });
      await page.goto(`${URL}/?ui=v2`, { waitUntil: 'domcontentloaded' });
      await expect.poll(() => held).toBeGreaterThan(0);
      await expect(page.getByTestId('global-power-off')).toBeVisible({ timeout: 40_000 });
    } finally {
      await server?.kill();
      await rm(dir, { recursive: true, force: true });
    }
  });
    }
  }
}

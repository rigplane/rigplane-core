import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test } from '@playwright/test';
import { journeyPort, startJourneyServer, type JourneyServerHandle } from './server-process';

// MOR-6639 diagnostic, not for merge: what a page says when it is opened while
// the rig link is already dropped. It only prints the visible words.
const PORT = journeyPort(18778);
const URL = `http://127.0.0.1:${PORT}`;

test.use({ locale: 'ru-RU' });

for (const view of ['info', 'controller', 'capabilities'].map((at) => ({ at, name: 'phone', width: 430, height: 932 }))) {
  test(`rig link dropped while the page loads, at ${view.at}: ${view.name}`, async ({ page }) => {
    test.setTimeout(90_000);
    await page.setViewportSize({ width: view.width, height: view.height });
    const dir = await mkdtemp(path.join(tmpdir(), 'rig-drop-'));
    const seam = path.join(dir, 'seam');
    let server: JourneyServerHandle | undefined;
    try {
      server = await startJourneyServer(PORT, 14_074_000, ['--rig-drop-file', seam]);
      const state = async () => (await (await page.request.get(`${URL}/api/v1/state`)).json());
      await expect.poll(state).toMatchObject({ connection: { radioReady: true } });
      let held = 0;
      await page.route(`**/api/v1/${view.at}*`, async (route) => {
        if (held++ === 0) await writeFile(seam, 'drop');
        await route.continue();
      });
      await page.goto(`${URL}/?ui=v2`, { waitUntil: 'domcontentloaded' });
      await expect.poll(() => held).toBeGreaterThan(0);
      await expect.poll(state).toMatchObject({ connection: { rigConnected: false } });
      await expect.poll(async () => (await state()).wsClients.control).toBeGreaterThan(0);
      // Let any notice that is going to appear do so before reading the page.
      await page.waitForTimeout(8_000);
      console.log(`WORDS ${view.at}: ${JSON.stringify(await page.locator('body').innerText())}`);
      console.log(`HEALTH ${view.at}: ${JSON.stringify((await state()).radioHealth)}`);
    } finally {
      await server?.kill();
      await rm(dir, { recursive: true, force: true });
    }
  });
}

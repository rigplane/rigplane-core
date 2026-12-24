import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test } from '@playwright/test';
import {
  expectControlLink, simState, STATION_ORIGIN, STATION_PORT, stationManagedTransmit,
} from '../remote/station';
import { journeyPort, startJourneyServer, type JourneyServerHandle } from './server-process';

/**
 * MOR-5777 — a radio switched off by its own button keeps the USB port open
 * and refuses every request. The page must say so in words and must not show
 * the last values as current, on a computer and on a phone.
 *
 * The journey fake (tests/e2e/journey_web_server.py: --rig-drop-file) refuses
 * while the file holds the word 'refuse'. Each row leaves three pictures.
 *
 * The keyed rows need a radio whose transmit state is observable, so they run
 * against the IC-7610 LAN simulator of tests/e2e/remote_web_server.py
 * (--refuse-file). No radio, no transmission.
 */

const PORT = journeyPort(18778);
const URL = `http://127.0.0.1:${PORT}`;

const VIEWS = [
  { name: 'computer', width: 1440, height: 900 },
  { name: 'phone', width: 430, height: 932 },
  { name: 'phone-landscape', width: 932, height: 430 },
] as const;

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
      // The top bar stays usable on the computer; the phone has none.
      const disconnect = overlay.getByRole('button', { name: 'Disconnect' });
      await expect(disconnect).toHaveCount(view.name === 'computer' ? 0 : 1);
      await snap('2-switched-off');

      await rm(seam);
      await expect(overlay).toHaveCount(0);
      await expect(page.getByTestId('radio-reason')).toHaveCount(0);
      await snap('3-on-again');

      if (view.name !== 'computer') {
        await writeFile(seam, 'refuse');
        await expect(overlay).toBeVisible();
        await disconnect.click();
        await page.getByTestId('confirm-dialog-confirm').click();
        await expect(overlay).toHaveCount(0);
        await snap('4-disconnected');
        // The radio is still switched off: only the page left. Opening the
        // page again connects it again.
        await page.reload({ waitUntil: 'domcontentloaded' });
        await expect(overlay).toBeVisible();
      }
    } finally {
      await server?.kill();
      await rm(dir, { recursive: true, force: true });
    }
  });
}

// Switched off while transmitting: the overlay covers the layout's PTT and
// UNKEY, so the page's own lamp and UNKEY must lie above it.
for (const view of VIEWS) {
  test(`keyed radio switched off by its button: ${view.name}`, async ({ page }, testInfo) => {
    test.setTimeout(120_000);
    const snap = (step: string) =>
      page.screenshot({ path: testInfo.outputPath(`${view.name}-${step}.png`), timeout: 15_000 });
    await page.setViewportSize({ width: view.width, height: view.height });
    let releases = 0;
    page.on('request', (request) => {
      if (new globalThis.URL(request.url()).pathname === '/api/v1/managed-transmit/command'
        && request.postDataJSON()?.operation === 'force_off') releases += 1;
    });
    const dir = await mkdtemp(path.join(tmpdir(), 'rig-refuse-'));
    const seam = path.join(dir, 'seam');
    let server: JourneyServerHandle | undefined;
    try {
      server = await startJourneyServer(
        STATION_PORT, null, ['--refuse-file', seam], 'tests/e2e/remote_web_server.py',
      );
      await page.goto(`${STATION_ORIGIN}/?ui=v2`, { waitUntil: 'domcontentloaded' });
      await expectControlLink();
      const keyed = await fetch(`${STATION_ORIGIN}/api/v1/managed-transmit/command`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ operation: 'transmit_on' }),
      });
      expect(keyed.status).toBe(202);
      await expect.poll(async () => (await simState()).ptt_on).toBe(true);
      await expect
        .poll(async () => (await stationManagedTransmit()).txObservation.observedPtt)
        .toBe('on');
      const overlay = page.getByTestId('global-power-off');
      const unkey = page.getByTestId('global-tx-unkey');
      await expect(overlay).toHaveCount(0);
      await expect(unkey).toHaveCount(0);

      await writeFile(seam, '');
      await expect(overlay).toBeVisible({ timeout: 20_000 });
      await expect(page.getByTestId('global-tx-indication')).toBeVisible();
      await expect(unkey).toBeVisible();
      await snap('4-keyed-switched-off');

      const underTheFinger = async () => {
        const box = (await unkey.boundingBox())!;
        const x = box.x + box.width / 2;
        const y = box.y + box.height / 2;
        const testId = await page.evaluate(
          ([px, py]) => document.elementFromPoint(px, py)?.getAttribute('data-testid'), [x, y] as const,
        );
        return { x, y, testId };
      };
      const finger = await underTheFinger();
      expect(finger.testId).toBe('global-tx-unkey');
      expect(releases).toBe(0);
      await page.mouse.click(finger.x, finger.y);
      await expect.poll(() => releases).toBe(1);

      // The radio refuses the release too, so it stays owed and stays offered,
      // from the keyboard as well.
      await expect
        .poll(async () => (await stationManagedTransmit()).managedTransmit)
        .toMatchObject({ intent: { kind: 'rx' }, releaseRequired: true });
      await expect(overlay).toBeVisible();
      expect((await underTheFinger()).testId).toBe('global-tx-unkey');
      await snap('5-release-refused');
      await unkey.focus();
      await page.keyboard.press('Enter');
      await expect.poll(() => releases).toBe(2);
    } finally {
      await server?.kill();
      await rm(dir, { recursive: true, force: true });
    }
  });
}

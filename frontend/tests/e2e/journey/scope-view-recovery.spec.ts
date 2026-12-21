import { expect, test, type WebSocket } from '@playwright/test';
import { openPanorama } from './panorama-ready';
import { journeyPort, startJourneyServer } from './server-process';

/**
 * A main-thread stall longer than the 6 s controller lease expires the session
 * (the heartbeat is a main-thread timer). The page re-claims silently, and the
 * user must find the scope exactly as it was left: the waterfall REF offset
 * and the open MORE panel are page-local view state, not radio state.
 */
const PORT = journeyPort(18984);
const BASE_URL = `http://127.0.0.1:${PORT}`;
const LEASE_STALL_MS = 8_000;

test('the scope keeps its REF offset and open MORE panel through a lease-expiring stall', async ({ page }, info) => {
  test.setTimeout(180_000);
  const sockets: WebSocket[] = [];
  page.on('websocket', (ws) => { if (ws.url().includes('/api/v1/ws')) sockets.push(ws); });
  const server = await startJourneyServer(PORT, 14_250_000,
    ['--model', 'IC-7610', '--evidence', info.outputPath('radio.jsonl')],
    'frontend/tests/e2e/journey/waterfall-auto-floor-server.py');
  try {
    await openPanorama(page, `${BASE_URL}/?ui=v2`);
    const increase = page.getByTestId('scope-ref')
      .getByRole('button', { name: /^Increase (scope reference|Waterfall offset)$/ });
    await increase.click({ timeout: 10_000 });
    await expect(page.getByTestId('scope-ref-value')).toHaveText('+5');
    await page.getByRole('button', { name: 'More scope controls' }).click({ timeout: 10_000 });
    await expect(page.getByRole('dialog', { name: 'More scope controls' })).toBeVisible();

    const opened = sockets.length;
    await page.evaluate(() => {
      (window as unknown as { __panel: Element | null }).__panel = document.querySelector('.spectrum-panel');
    });
    await page.evaluate((ms) => {
      const start = performance.now();
      while (performance.now() - start < ms) { /* hold the main thread past the lease */ }
    }, LEASE_STALL_MS);

    // The lease really expired: the page has re-attached on a fresh socket.
    await expect.poll(() => sockets.length, { message: 'the page re-attached after the lease loss' })
      .toBeGreaterThan(opened);

    await expect(page.getByTestId('scope-ref-value')).toHaveText('+5');
    await expect(page.getByRole('dialog', { name: 'More scope controls' })).toBeVisible();
    expect(await page.evaluate(() => {
      const kept = (window as unknown as { __panel: Element | null }).__panel;
      return kept !== null && kept.isConnected && kept === document.querySelector('.spectrum-panel');
    })).toBe(true);
  } finally {
    await server.kill();
  }
});

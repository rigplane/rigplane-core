import { expect, test } from '@playwright/test';
import {
  BROADCAST_LW_MW_BANDS,
  BROADCAST_SW_BANDS,
} from '../../../src/components-v2/controls/broadcast-presets';
import { journeyPort, startJourneyServer } from './server-process';

test('Standard Broadcast tunes both preset groups and keeps presets out of Settings', async ({ page }) => {
  test.setTimeout(90_000);
  const port = journeyPort(18776);
  const server = await startJourneyServer(port, 14_074_000);
  const timeout = 5_000;

  try {
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.goto(`http://127.0.0.1:${port}/?ui=v2`, { waitUntil: 'domcontentloaded', timeout });
    await expect(page.getByRole('status').and(page.getByTitle('Control WebSocket: connected')))
      .toBeVisible({ timeout });

    const bands = page.locator('.left-sidebar [data-panel-id="band"]');
    await bands.getByRole('button', { name: 'Broadcast', exact: true }).click({ timeout });

    const readout = page.locator('.receiver-instrument [data-vfo-freq]').first();
    for (const preset of [BROADCAST_LW_MW_BANDS[1]!, BROADCAST_SW_BANDS[0]!]) {
      const button = bands.getByRole('button', { name: preset.name, exact: true });
      await button.click({ timeout });
      await expect(button).toHaveAttribute('data-active', 'true', { timeout });
      await expect.poll(
        async () => Number(((await readout.textContent({ timeout })) ?? '').replace(/\D/g, '')),
        { timeout },
      ).toBe(preset.freq);
    }

    await page.getByRole('button', { name: 'Radio Controls', exact: true }).click({ timeout });
    const dialog = page.getByRole('dialog', { name: 'RigPlane / Settings', exact: true });
    await expect(dialog).toBeVisible({ timeout });
    // MOR-6325: a section page mounts when it is first chosen; open the one that
    // holds the display preferences so the absence check below covers it.
    await dialog.getByRole('button', { name: 'Appearance and tuning', exact: true }).click({ timeout });
    await expect(dialog.getByTestId('settings-page-appearance')).toBeVisible({ timeout });
    await expect(dialog.locator('.band-tabs')).toHaveCount(0, { timeout });
    for (const { name } of [...BROADCAST_LW_MW_BANDS, ...BROADCAST_SW_BANDS]) {
      await expect(dialog.getByRole('button', { name, exact: true, includeHidden: true }))
        .toHaveCount(0, { timeout });
    }
  } finally {
    await server.kill();
  }
});

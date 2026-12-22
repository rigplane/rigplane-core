/**
 * MOR-5791 C1 verifies the regrouped desktop Settings dialog: locale-keyed
 * section order on the flagship layout, and the single transmit-audio home
 * reached from the standard-face mic-gain popover. Viewports stay at or above
 * 640 px in both dimensions: below that the app mounts the mobile skin, which
 * has no desktop Settings dialog.
 */
import { expect, test } from '@playwright/test';

for (const width of [1280, 660]) {
  test(`desktop Settings groups and the transmit audio link at ${width}×800`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded', timeout: 5_000 });
    await expect(page.getByRole('status').and(page.getByTitle('Control WebSocket: connected')))
      .toBeVisible({ timeout: 5_000 });
    await page.getByRole('button', { name: 'Radio Controls', exact: true }).click({ timeout: 5_000 });

    const settings = page.getByRole('dialog', { name: 'Settings', exact: true });
    const sections = settings.locator('.settings-content > .collapsible-panel > .panel-header-row .title');
    // desktop-v2 declares every operating surface, so only Appearance and
    // tuning plus Transmit remain; the Listening slot belongs to PR C3.
    await expect(sections).toHaveText(['Appearance and tuning', 'Transmit'], { timeout: 5_000 });

    const transmit = settings.getByRole('button', { name: 'Transmit', exact: true });
    await transmit.click({ timeout: 5_000 });
    await expect(transmit).toHaveAttribute('aria-expanded', 'false', { timeout: 5_000 });
    await settings.getByRole('button', { name: 'Close', exact: true }).click({ timeout: 5_000 });

    // Standard adjusts mic gain in a popover. The shared TX LEVELS dialog's
    // equivalent link is exercised in the desktop fallback component test.
    await page.getByRole('button', { name: 'MIC GAIN settings', exact: true }).click({ timeout: 5_000 });
    await page.getByTestId('standard-tx-settings-popover')
      .getByRole('link', { name: 'Microphone and input device settings', exact: true })
      .click({ timeout: 5_000 });

    await expect(transmit).toHaveAttribute('aria-expanded', 'true', { timeout: 5_000 });
    await expect(transmit).toBeInViewport({ timeout: 5_000 });
    await expect(transmit).toBeFocused({ timeout: 5_000 });
    await expect(settings.getByRole('group', { name: 'Microphone processing', exact: true }))
      .toBeInViewport({ timeout: 5_000 });
  });
}

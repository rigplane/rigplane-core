import { expect, test } from '@playwright/test';

for (const width of [1280, 660]) {
  test(`desktop Settings groups and the transmit audio link at ${width}×800`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await page.goto('/?ui=v2&layout=desktop-v2&locale=en-US', { waitUntil: 'domcontentloaded', timeout: 5_000 });
    await expect(page.getByRole('status').and(page.getByTitle('Control WebSocket: connected')))
      .toBeVisible({ timeout: 5_000 });
    await page.getByRole('button', { name: 'Radio Controls', exact: true }).click({ timeout: 5_000 });

    const settings = page.getByRole('dialog', { name: 'Settings', exact: true });
    const sections = settings.locator('.settings-content > .collapsible-panel > .panel-header-row .title');
    await expect(sections).toHaveText([
      'Appearance', 'Transmit audio (this browser)', 'Broadcast bands', 'Back up layout',
    ], { timeout: 5_000 });
    const backup = settings.getByRole('button', { name: 'Export layout', exact: true });
    await backup.scrollIntoViewIfNeeded({ timeout: 5_000 });
    await expect(backup).toBeInViewport({ timeout: 5_000 });
    await expect.poll(
      () => settings.locator('.settings-content').evaluate((body) => body.scrollTop, undefined, { timeout: 5_000 }),
      { timeout: 5_000 },
    ).toBeGreaterThan(0);

    const audio = settings.getByRole('button', { name: 'Transmit audio (this browser)', exact: true });
    await audio.click({ timeout: 5_000 });
    await expect(audio).toHaveAttribute('aria-expanded', 'false', { timeout: 5_000 });
    await settings.getByRole('button', { name: 'Close', exact: true }).click({ timeout: 5_000 });

    // Standard uses a popover for mic gain. The shared TX LEVELS dialog's
    // equivalent link is exercised in the desktop fallback component test.
    await page.getByRole('button', { name: 'MIC GAIN settings', exact: true }).click({ timeout: 5_000 });
    await page.getByTestId('standard-tx-settings-popover')
      .getByRole('link', { name: 'Microphone and input device settings', exact: true })
      .click({ timeout: 5_000 });

    await expect(audio).toHaveAttribute('aria-expanded', 'true', { timeout: 5_000 });
    await expect(audio).toBeInViewport({ timeout: 5_000 });
    await expect(audio).toBeFocused({ timeout: 5_000 });
    await expect(settings.getByRole('group', { name: 'Microphone processing', exact: true }))
      .toBeInViewport({ timeout: 5_000 });
  });
}

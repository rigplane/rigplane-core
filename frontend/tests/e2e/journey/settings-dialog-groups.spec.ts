/**
 * MOR-6325 rebuilds the desktop Settings dialog like the program's Settings
 * window: a section menu on the left, one page at a time. Viewports stay at
 * or above 640 px in both dimensions: below that the app mounts the mobile
 * skin, which has no desktop Settings dialog.
 */
import { expect as baseExpect, test } from '@playwright/test';

// MOR-6321: the spec checks which groups the dialog shows, not how fast. No
// wait here has its own limit, so only the test timeout ends a stuck run.
const expect = baseExpect.configure({ timeout: 0 });
test.use({ navigationTimeout: 0 });

for (const width of [1280, 660]) {
  test(`desktop Settings menu and the transmit audio link at ${width}×800`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('status').and(page.getByTitle('Control WebSocket: connected')))
      .toBeVisible();
    await page.getByRole('button', { name: 'Radio Controls', exact: true }).click({ timeout: 0 });

    const settings = page.getByRole('dialog', { name: 'RigPlane / Settings', exact: true });
    await expect(settings).toBeVisible();
    const title = settings.getByTestId('settings-page-title');

    if (width === 1280) {
      const menu = settings.getByTestId('settings-menu');
      const menuButtons = menu.getByRole('button');
      // desktop-v2 declares every operating surface, so only Transmit plus
      // Appearance and tuning show; the Listening slot belongs to PR C3.
      await expect(menuButtons).toHaveText(['Transmit', 'Appearance and tuning']);

      // The first item is chosen on a plain open, with its page below the title.
      await expect(menuButtons.first()).toHaveAttribute('aria-current', 'true');
      await expect(title).toHaveText('Transmit');
      await expect(settings.getByTestId('settings-page-transmit')).toBeVisible();

      await menu.getByRole('button', { name: 'Appearance and tuning', exact: true })
        .click({ timeout: 0 });
    } else {
      // Narrow dialog: the section menu moves above the page, as the program does.
      await expect(title).toHaveText('Transmit');
      await expect(settings.getByTestId('settings-page-transmit')).toBeVisible();

      const sectionButton = settings.getByTestId('settings-section-button');
      await expect(sectionButton).toContainText('Transmit');
      const pickerBox = await sectionButton.boundingBox();
      const pageBox = await settings.getByTestId('settings-page').boundingBox();
      expect(pickerBox).not.toBeNull();
      expect(pageBox).not.toBeNull();
      expect(pickerBox!.x).toBeCloseTo(pageBox!.x, 0);
      expect(pickerBox!.y + pickerBox!.height).toBeLessThan(pageBox!.y);
      await sectionButton.click({ timeout: 0 });
      await settings
        .getByRole('menuitem', { name: 'Appearance and tuning', exact: true })
        .click({ timeout: 0 });
    }
    await expect(title).toHaveText('Appearance and tuning');
    await expect(settings.getByTestId('settings-page-appearance')).toBeVisible();
    await expect(settings.getByTestId('workspace-import-file-button'))
      .toHaveText('Choose file');
    await settings.getByRole('button', { name: 'Close', exact: true }).click({ timeout: 0 });

    // Standard adjusts mic gain in a popover. The shared TX LEVELS dialog's
    // equivalent link is exercised in the desktop fallback component test.
    await page.getByRole('button', { name: 'MIC GAIN settings', exact: true }).click({ timeout: 0 });
    await page.getByTestId('standard-tx-settings-popover')
      .getByRole('link', { name: 'Microphone and input device settings', exact: true })
      .click({ timeout: 0 });

    await expect(title).toHaveText('Transmit');
    await expect(title).toBeFocused();
    // Bare mode renders the two mic choices as a radiogroup under the card
    // heading (build point 1), not the old fieldset group.
    await expect(settings.getByRole('radiogroup', { name: 'Microphone processing', exact: true }))
      .toBeInViewport();
  });
}

/**
 * MOR-6325 verifies the rebuilt desktop Settings dialog stays unclipped:
 * the dialog and its page never scroll sideways, the TX input device card
 * (help is a tooltip, MOR-6159) is reachable, and a long page scrolls. Viewports stay at or above 640 px in both
 * dimensions: below that the app mounts the mobile skin, which has no
 * desktop Settings dialog.
 */
import { expect, test } from '@playwright/test';

test('desktop Settings fits the viewport and scrolls to the TX input device card', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded', timeout: 5_000 });
  await expect(page.getByRole('status').and(page.getByTitle('Control WebSocket: connected')))
    .toBeVisible({ timeout: 5_000 });
  await page.getByRole('button', { name: 'Radio Controls', exact: true }).click({ timeout: 5_000 });

  const dialog = page.getByRole('dialog', { name: 'RigPlane / Settings', exact: true });
  const panel = page.getByTestId('ui-dialog-panel');
  const sheet = page.getByTestId('settings-dialog');
  const card = dialog.getByTestId('settings-card-tx-input');
  await expect(dialog).toBeVisible({ timeout: 5_000 });
  await expect(card.getByRole('heading', { name: 'TX input device', exact: true }))
    .toHaveAttribute('title', /^The device this browser captures for transmission\./, { timeout: 5_000 });

  for (const height of [720, 800, 660]) {
    await test.step(`Settings at 1280×${height}`, async () => {
      await page.setViewportSize({ width: 1280, height });

      // Nothing needs sideways scrolling: the dialog, the sheet and the
      // page all fit their own width.
      for (const region of [panel, sheet, dialog]) {
        await expect
          .poll(
            () => region.evaluate((element) => element.scrollWidth <= element.clientWidth + 1),
            { timeout: 5_000, message: 'Settings never scrolls sideways' },
          )
          .toBe(true);
      }

      // Dialog fits the viewport.
      const panelBox = await panel.boundingBox();
      expect(panelBox, 'dialog box').not.toBeNull();
      expect(panelBox!.x, 'dialog left').toBeGreaterThanOrEqual(0);
      expect(panelBox!.y, 'dialog top').toBeGreaterThanOrEqual(0);
      expect(panelBox!.x + panelBox!.width, 'dialog right').toBeLessThanOrEqual(1280);
      expect(panelBox!.y + panelBox!.height, 'dialog bottom').toBeLessThanOrEqual(height);

      // The body scrolls down to the TX input device card.
      await panel.evaluate((element) => { element.scrollTop = element.scrollHeight; });
      const scrolledBox = (await panel.boundingBox())!;
      const cardBox = await card.boundingBox();
      expect(cardBox, 'card box').not.toBeNull();
      expect(cardBox!.x, 'card left').toBeGreaterThanOrEqual(scrolledBox.x - 1);
      expect(cardBox!.y, 'card top').toBeGreaterThanOrEqual(scrolledBox.y - 1);
      expect(cardBox!.x + cardBox!.width, 'card right')
        .toBeLessThanOrEqual(scrolledBox.x + scrolledBox.width + 1);
      expect(cardBox!.y + cardBox!.height, 'card bottom')
        .toBeLessThanOrEqual(scrolledBox.y + scrolledBox.height + 1);

      if (height === 800) {
        // The Transmit page fits without scrolling at 800px.
        const scrolled = await panel.evaluate((element) => ({
          extra: element.scrollHeight - element.clientHeight,
          position: element.scrollTop,
        }));
        expect(scrolled.extra, 'pixels to scroll at 800px').toBe(0);
        expect(scrolled.position, 'body not scrolled').toBe(0);
      }
    });
  }

  await test.step('a page taller than the dialog scrolls at 1280×660', async () => {
    // The Transmit page fits at this height since its explanations became
    // tooltips, so user scrolling is checked on the longer Appearance page.
    await page.setViewportSize({ width: 1280, height: 660 });
    await dialog.getByRole('button', { name: 'Appearance and tuning' }).click({ timeout: 5_000 });
    // Setting scrollTop alone also works when the dialog hides its overflow,
    // so the overflow mode is checked too.
    await expect
      .poll(() => panel.evaluate((element) => element.scrollHeight - element.clientHeight),
        { timeout: 5_000, message: 'taller than the dialog at 660px' })
      .toBeGreaterThan(0);
    const scrolled = await panel.evaluate((element) => {
      element.scrollTop = element.scrollHeight;
      return { position: element.scrollTop, overflowY: getComputedStyle(element).overflowY };
    });
    expect(scrolled.position, 'body scrolled').toBeGreaterThan(0);
    expect(['auto', 'scroll'], 'the user can scroll').toContain(scrolled.overflowY);
  });
});

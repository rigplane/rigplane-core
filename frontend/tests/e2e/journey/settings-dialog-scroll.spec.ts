/**
 * MOR-5908 verifies that desktop Settings panels stay unclipped and the dialog
 * body scrolls to the TX input help. The 600px case holds the desktop layout
 * across the app's mobile breakpoint while Chromium resizes the viewport.
 */
import { expect, test } from '@playwright/test';

test('desktop Settings fits the viewport and scrolls to TX input device help', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded', timeout: 5_000 });
  await expect(page.getByRole('status').and(page.getByTitle('Control WebSocket: connected')))
    .toBeVisible({ timeout: 5_000 });
  await page.getByRole('button', { name: 'Radio Controls', exact: true }).click({ timeout: 5_000 });

  const dialog = page.getByRole('dialog', { name: 'Settings', exact: true });
  const panelRegions = dialog.locator(
    '.collapsible-panel, .collapsible-panel[data-collapsed="false"] > .panel-content',
  );
  const help = dialog.getByRole('group', { name: 'TX input device', exact: true })
    .getByText(/^The device this browser captures for transmission\./);
  await expect(dialog).toBeVisible({ timeout: 5_000 });
  await expect(help).toBeVisible({ timeout: 5_000 });

  for (const height of [720, 800, 600]) {
    await test.step(`Settings at 1280×${height}`, async () => {
      if (height === 600) {
        await page.evaluate(() => {
          window.addEventListener('resize', (event) => {
            if (window.innerHeight === 600) event.stopImmediatePropagation();
          }, { capture: true });
        });
      }
      await page.setViewportSize({ width: 1280, height });

      await expect.poll(
        () => panelRegions.evaluateAll((regions) => regions
          .filter((region) => region.scrollHeight > region.clientHeight + 1)
          .map((region) => region.closest('.collapsible-panel')?.getAttribute('data-panel-id'))),
        { timeout: 5_000, message: 'Panel roots and expanded panel contents fit their content' },
      ).toEqual([]);

      await expect.poll(
        () => help.evaluate((element, requireScroll) => {
          const body = element.closest<HTMLElement>('.settings-content');
          const modal = body?.closest('.settings-modal');
          if (!body || !modal) throw new Error('TX input device help is outside the desktop Settings body');

          body.scrollTop = body.scrollHeight;
          const bodyRect = body.getBoundingClientRect();
          const modalRect = modal.getBoundingClientRect();
          const helpRect = element.getBoundingClientRect();
          const { innerWidth, innerHeight } = window;

          return {
            viewport: { width: innerWidth, height: innerHeight },
            dialogFits: modalRect.top >= 0 && modalRect.bottom <= innerHeight &&
              modalRect.left >= 0 && modalRect.right <= innerWidth,
            helpFits: helpRect.top >= Math.max(bodyRect.top, modalRect.top, 0) &&
              helpRect.bottom <= Math.min(bodyRect.bottom, modalRect.bottom, innerHeight) &&
              helpRect.left >= Math.max(bodyRect.left, modalRect.left, 0) &&
              helpRect.right <= Math.min(bodyRect.right, modalRect.right, innerWidth),
            bodyScrollsWhenRequired: !requireScroll ||
              (body.scrollHeight > body.clientHeight && body.scrollTop > 0 &&
                ['auto', 'scroll'].includes(getComputedStyle(body).overflowY)),
          };
        }, height === 600, { timeout: 5_000 }),
        { timeout: 5_000, message: 'Settings stays in the viewport and its body scrolls to the TX input help' },
      ).toEqual({
        viewport: { width: 1280, height },
        dialogFits: true,
        helpFits: true,
        bodyScrollsWhenRequired: true,
      });
    });
  }
});

import { test, expect, type Page } from '@playwright/test';
import { prepareExtensionPage, type ExtensionPageOptions } from './local-extension-page';
import type { LocalExtensionDescriptor } from '../../../src/lib/local-extensions/manifest';

/**
 * MOR-6412 — the first-open place of a floating window never covers PTT or
 * UNKEY; a place the user saved is left alone; where no clear place exists
 * the window opens collapsed.
 */

const CW: LocalExtensionDescriptor =
  { id: 'cw-console', entry: '/ext/cw-console.js', mount: 'floating-overlay', title: 'CW CONSOLE' };
const ASSISTANT: LocalExtensionDescriptor =
  { id: 'assistant', entry: '/ext/assistant.js', mount: 'floating-overlay', title: 'ASSISTANT' };
const PTT = '[data-testid="rx-tx-key"]';
const UNKEY = '[data-testid="rx-tx-unkey"]';

async function open(page: Page, width: number, height: number, options: ExtensionPageOptions) {
  await page.setViewportSize({ width, height });
  await prepareExtensionPage(page, options);
  await page.goto('/');
  await expect(page.locator('.local-extension-panel')).toHaveCount(options.extensions.length);
  await page.evaluate(() => document.fonts.ready);
}

/** Selectors whose centre is hit and with no floating window over the centre or the edges. */
function uncovered(page: Page, selectors: string[]): Promise<string[]> {
  return page.evaluate((list) => list.filter((selector) => {
    const element = document.querySelector(selector);
    if (!element) return false;
    const { left, top, right, bottom } = element.getBoundingClientRect();
    const x = (left + right) / 2;
    const y = (top + bottom) / 2;
    return element.contains(document.elementFromPoint(x, y))
      && [[x, top + 6], [x, bottom - 6], [left + 6, y], [right - 6, y]]
        .every(([px, py]) => !document.elementFromPoint(px, py)?.closest('.local-extension-host'));
  }), selectors);
}

const storedLayout = (page: Page) =>
  page.evaluate(() => localStorage.getItem('rigplane:local-extension-dock-layout:v2'));

for (const [width, height] of [[1600, 900], [1280, 800]]) {
  for (const extensions of [[CW], [ASSISTANT, CW]]) {
    test(`fresh profile, ${extensions.length} window(s): PTT and UNKEY stay visible at ${width}x${height}`, async ({ page }) => {
      await open(page, width, height, { extensions });
      await expect.poll(() => uncovered(page, [PTT, UNKEY])).toEqual([PTT, UNKEY]);
      const panels = page.locator('.local-extension-panel[data-local-extension-dock-mode="floating"]');
      await expect(panels).toHaveCount(extensions.length);
      for (const panel of await panels.all()) {
        const box = (await panel.boundingBox())!;
        expect(box.x).toBeGreaterThanOrEqual(0);
        expect(box.y).toBeGreaterThanOrEqual(0);
        expect(box.x + box.width).toBeLessThanOrEqual(width);
        expect(box.y + box.height).toBeLessThanOrEqual(height);
      }
      expect(await storedLayout(page)).toBeNull();
    });
  }

  test(`a saved place over UNKEY is left alone at ${width}x${height}`, async ({ page }) => {
    await open(page, width, height, { extensions: [] });
    const target = (await page.locator(UNKEY).boundingBox())!;
    const position = { x: Math.round(Math.min(target.x, width - 560)), y: Math.round(Math.max(0, target.y - 60)) };
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    await open(page, width, height, {
      extensions: [CW],
      layout: { version: 2, extensions: { 'cw-console': { mode: 'floating', position } } },
    });
    // The host has seen the buttons and had frames to act on them.
    await expect(page.locator(UNKEY)).toBeVisible();
    await page.waitForTimeout(300);
    const box = (await page.locator('.local-extension-panel').boundingBox())!;
    expect({ x: Math.round(box.x), y: Math.round(box.y) }).toEqual(position);
    expect(await uncovered(page, [UNKEY])).toEqual([]);
  });
}

test('phone width: a fresh window opens collapsed and Restore opens it', async ({ page }) => {
  await open(page, 390, 844, { extensions: [CW] });
  const panel = page.locator('.local-extension-panel');
  await expect(panel).toHaveAttribute('data-local-extension-dock-mode', 'collapsed');
  expect(await uncovered(page, ['.ptt-fab'])).toEqual(['.ptt-fab']);
  expect(await storedLayout(page)).toBeNull();

  await page.getByRole('button', { name: 'Restore CW CONSOLE' }).click();
  await expect(panel).toHaveAttribute('data-local-extension-dock-mode', 'floating');
  await page.waitForTimeout(300);
  await expect(panel).toHaveAttribute('data-local-extension-dock-mode', 'floating');
});

for (const version of [1, 2] as const) {
  test(`a stored v${version} mode without a position is not a saved place`, async ({ page }) => {
    await open(page, 390, 844, {
      extensions: [CW], layout: { version, extensions: { 'cw-console': { mode: 'floating' } } },
    });
    await expect(page.locator('.local-extension-panel'))
      .toHaveAttribute('data-local-extension-dock-mode', 'collapsed');
    expect(await uncovered(page, ['.ptt-fab'])).toEqual(['.ptt-fab']);
  });
}

for (const [width, height] of [[1600, 900], [1280, 800]]) {
  test(`meter-like page updates cost no layout work once a window is placed at ${width}x${height}`, async ({ page }) => {
    await page.addInitScript(() => {
      const counter = window as unknown as { buttonSearches: number };
      counter.buttonSearches = 0;
      const search = Document.prototype.querySelectorAll;
      Document.prototype.querySelectorAll = function (this: Document, selector: string) {
        if (selector.includes('data-rp-unkey')) counter.buttonSearches += 1;
        return search.call(this, selector);
      } as typeof search;
    });
    await open(page, width, height, { extensions: [CW] });
    await expect.poll(() => uncovered(page, [PTT, UNKEY])).toEqual([PTT, UNKEY]);
    await page.waitForTimeout(500);
    const searches = await page.evaluate(async () => {
      const counter = window as unknown as { buttonSearches: number };
      const before = counter.buttonSearches;
      const meter = document.body.appendChild(document.createElement('div'));
      for (let frame = 0; frame < 30; frame += 1) {
        meter.replaceChildren(document.createElement('span'));
        await new Promise(requestAnimationFrame);
      }
      meter.remove();
      return { before, during: counter.buttonSearches - before };
    });
    expect(searches.before).toBeGreaterThan(0);
    expect(searches.during).toBe(0);
  });
}

import { test, expect, type Page } from '@playwright/test';
import { prepareExtensionPage, type ExtensionPageOptions } from './local-extension-page';
import type { LocalExtensionDescriptor } from '../../../src/lib/local-extensions/manifest';

/**
 * MOR-6379 — collapsed local-extension pills must not cover the PTT button.
 *
 * On the phone layout the collapsed ASSISTANT / CW CONSOLE pills were
 * stretched to 180 px by a later narrow-screen rule (same specificity as
 * the collapsed `min-height: 0`) and sat at `bottom: 8px`, over the fixed
 * bottom bar holding the PTT button. The fix keeps collapsed panels at
 * `min-height: 0` and lifts the collapsed stack above the bar, so the
 * centre of the PTT button must hit PTT, every pill must stay short, and
 * every pill bottom must stay at or above the bar top — before and after
 * a reload, and with the TX settings sheet hiding the pills entirely.
 *
 * MOR-6398 — the pills then still covered the scroller's last row and the
 * step picker's lowest rows, and an EXPANDED panel opened over the bottom
 * bar / the landscape PTT bar. The later tests pin: the last scroller
 * control and the picker's lowest row end above the pills; an expanded
 * panel ends above the bar (portrait) or starts below the landscape
 * overlay bar, stays inside the viewport, scrolls inside itself, and the
 * PTT centre hits PTT.
 */

// Fakes built from the real manifest types (`manifest.ts`): the host only
// mounts same-origin entries it read from the manifest, then loads each
// entry script, which registers itself on the host API.
const EXTENSIONS: LocalExtensionDescriptor[] = [
  { id: 'assistant', entry: '/ext/assistant.js', mount: 'floating-overlay', title: 'ASSISTANT' },
  { id: 'cw-console', entry: '/ext/cw-console.js', mount: 'floating-overlay', title: 'CW CONSOLE' },
];

// Saved collapsed choice, in the legacy v1 shape the host still reads
// (`dock-layout.ts`: v2 key first, then this v1 fallback).
const dockLayoutV1: ExtensionPageOptions['layout'] = {
  version: 1,
  extensions: {
    assistant: { mode: 'collapsed' },
    'cw-console': { mode: 'collapsed' },
  },
};

test.use({ hasTouch: true, isMobile: true });

async function settled(page: Page, pills = 2, layoutRoot = '.m-layout') {
  await expect(page.locator(layoutRoot)).toBeVisible();
  await expect(page.locator('.m-ls-ptt, .m-tuning-strip .ptt-fab')).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  // The extensions registered; `pills` of them rendered as collapsed pills.
  await expect(page.locator('.local-extension-pill')).toHaveCount(pills);
}

type Clearance = {
  pttHitsPtt: boolean;
  hitHtml: string;
  pillHeights: number[];
  pillBottoms: number[];
  stripTop: number;
};

function clearanceScript(): Clearance {
  const ptt = document.querySelector<HTMLElement>('.m-tuning-strip .ptt-fab');
  if (!ptt) throw new Error('the .ptt-fab button is missing');
  const strip = document.querySelector<HTMLElement>('.m-tuning-strip');
  if (!strip) throw new Error('the .m-tuning-strip bar is missing');
  const pttRect = ptt.getBoundingClientRect();
  const hit = document.elementFromPoint(pttRect.left + pttRect.width / 2, pttRect.top + pttRect.height / 2);
  // The visible button is the pill; a collapsed panel stays laid out but
  // hidden (MOR-6341), so it takes no pointer and is not measured.
  const pills = Array.from(document.querySelectorAll<HTMLElement>('.local-extension-pill'));
  if (pills.length !== 2) throw new Error(`expected 2 collapsed pills, found ${pills.length}`);
  return {
    pttHitsPtt: hit instanceof Element && hit.closest('.ptt-fab') !== null,
    hitHtml: hit instanceof Element ? (hit.outerHTML ?? '').slice(0, 120) : String(hit),
    pillHeights: pills.map((pill) => pill.getBoundingClientRect().height),
    pillBottoms: pills.map((pill) => pill.getBoundingClientRect().bottom),
    stripTop: strip.getBoundingClientRect().top,
  };
}

async function expectClearance(page: Page, where: string) {
  const measured = await page.evaluate(clearanceScript);
  expect(measured.pttHitsPtt, `${where}: the PTT centre must hit PTT, hit ${measured.hitHtml}`).toBe(true);
  for (const height of measured.pillHeights) {
    expect(height, `${where}: collapsed pill height ${height} must stay under 50px`).toBeLessThan(50);
  }
  for (const bottom of measured.pillBottoms) {
    // Sub-pixel rounding: 1px tolerance, never a real overlap.
    expect(bottom, `${where}: pill bottom ${bottom} must stay at or above the bar top ${measured.stripTop}`)
      .toBeLessThanOrEqual(measured.stripTop + 1);
  }
}

test('collapsed extension pills stay clear of the PTT button (MOR-6379)', async ({ page }) => {
  const writes = await prepareExtensionPage(page, { extensions: EXTENSIONS, layout: dockLayoutV1 });
  for (const viewport of [{ width: 390, height: 844 }, { width: 600, height: 1100 }]) {
    const size = `${viewport.width}×${viewport.height}`;
    await page.setViewportSize(viewport);
    await page.goto('/');
    await settled(page);
    await expectClearance(page, `${size} first load`);

    await page.reload();
    await settled(page);
    await expectClearance(page, `${size} after reload`);
  }
  expect(writes).toEqual([]);
});

test('open TX settings sheet hides the pills, closing shows them (MOR-6379)', async ({ page }) => {
  await prepareExtensionPage(page, { extensions: EXTENSIONS, layout: dockLayoutV1 });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await settled(page);

  const pills = page.locator('.local-extension-pill');
  await expect(pills).toHaveCount(2);
  // The TX chip panel holds the button that opens the TX settings sheet.
  await page.locator('button[aria-controls="m-chip-panel-tx"]').click();
  // Keep the settings button near the top of the scroller so the fixed
  // pills (bottom-anchored) can never take the click instead of it.
  await page.locator('.m-content').evaluate((element) => { element.scrollTop = 0; });
  await page.locator('.m-tx-settings-btn').click();
  await expect(page.locator('.m-sheet-backdrop')).toBeVisible();
  await expect(pills.first()).toBeHidden();
  await expect(pills.nth(1)).toBeHidden();

  // Backdrop click dismisses the sheet (250 ms slide-out); click near the
  // top-left corner, above the sheet, so the sheet itself never takes it.
  await page.locator('.m-sheet-backdrop').click({ position: { x: 10, y: 10 } });
  await expect(page.locator('.m-sheet-backdrop')).toHaveCount(0);
  await expect(pills.first()).toBeVisible();
  await expect(pills.nth(1)).toBeVisible();
});

test('collapsed pills leave the last scroller row and the step picker reachable (MOR-6398)', async ({ page }) => {
  await prepareExtensionPage(page, { extensions: EXTENSIONS, layout: dockLayoutV1 });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await settled(page);

  const pillTop = await page.locator('.local-extension-pill').evaluateAll((pills) =>
    Math.min(...pills.map((pill) => pill.getBoundingClientRect().top)));
  const scroller = page.locator('.m-content');
  await scroller.evaluate((el) => { el.scrollTop = 0; });
  const scrollBox = (await scroller.boundingBox())!;
  expect(scrollBox.y + scrollBox.height, 'the scrollport ends above the pills at scroll top')
    .toBeLessThanOrEqual(pillTop + 1);

  await scroller.evaluate((el) => { el.scrollTop = el.scrollHeight; });
  const essentials = scroller.locator('#m-chip-panel-essentials');
  for (const name of ['NB', 'NR', 'NOTCH']) {
    const box = (await essentials.getByRole('button', { name, exact: true }).boundingBox())!;
    expect(box.y, `${name} can scroll into the scrollport`).toBeGreaterThanOrEqual(scrollBox.y - 1);
    expect(box.y + box.height, `${name} is fully inside the scrollport`)
      .toBeLessThanOrEqual(scrollBox.y + scrollBox.height + 1);
  }

  await page.locator('.m-tune-step').click();
  // MOR-7259: a locked PTT must release on the first touch here too.
  await expectClearance(page, 'step list open');
  const lastStep = page.locator('.m-step-option').last();
  await lastStep.scrollIntoViewIfNeeded();
  const stepBox = (await lastStep.boundingBox())!;
  expect(stepBox.y + stepBox.height, 'the last tuning step ends above the pills').toBeLessThanOrEqual(pillTop + 1);
  await lastStep.click();
  await expect(page.locator('.m-step-picker')).toHaveCount(0);
});

test('the scroller and step picker keep their normal spacing without collapsed pills (MOR-6398)', async ({ page }) => {
  await prepareExtensionPage(page, { extensions: [] });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await settled(page, 0);

  await expect(page.locator('.m-content')).toHaveCSS('margin-bottom', '0px');
  await page.locator('.m-tune-step').click();
  await expect(page.locator('.m-step-picker')).toHaveCSS('margin-bottom', '4px');
});

const openPanel = '.local-extension-panel:not(.local-extension-panel--collapsed)';

async function expectPhoneSheet(page: Page, landscape: boolean) {
  const panel = page.locator(openPanel);
  await expect(panel).toHaveCount(1);
  await expect(panel.locator('.local-extension-content > div')).toHaveCount(1);
  await expect(panel.locator('[aria-label^="Dock "], [aria-label^="Float "], [data-local-extension-resize]'))
    .toHaveCount(0);
  await expect.poll(() => panel.evaluate((sheet, horizontal) => {
    const bounds = (selector: string) => document.querySelector(selector)!.getBoundingClientRect();
    const box = sheet.getBoundingClientRect();
    const pills = bounds('.local-extension-pills');
    const content = sheet.querySelector('.local-extension-content')!;
    const keys = horizontal ? ['.m-ls-ptt', '.m-ls-unkey'] : ['.m-tuning-strip .ptt-fab'];
    return {
      keys: keys.every((selector) => {
        const key = document.querySelector(selector)!;
        const r = key.getBoundingClientRect();
        return key.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
      }),
      scrolls: content.clientHeight > 0 && content.scrollHeight > content.clientHeight,
      clearAbove: box.top >= bounds(horizontal ? '.m-ls-overlay' : '.m-content').bottom - 1,
      clearBelow: box.bottom <= pills.top + 1
        && pills.bottom <= (horizontal ? innerHeight : bounds('.m-tuning-strip').top) + 1,
      fullWidth: box.width >= innerWidth - 32,
    };
  }, landscape)).toEqual({ keys: true, scrolls: true, clearAbove: true, clearBelow: true, fullWidth: true });
}

for (const [width, height] of [[390, 844], [844, 390], [700, 390]]) {
  test(`saved placement becomes a single scrollable phone sheet at ${width}×${height}`, async ({ page }) => {
    const landscape = width > height;
    await prepareExtensionPage(page, {
      extensions: EXTENSIONS, contentHeight: 1200,
      layout: { version: 2, extensions: {
        assistant: { mode: 'floating', position: { x: 420, y: 0 }, size: { width: 600, height: 800 } },
        'cw-console': { mode: 'dock-bottom' },
      } },
    });
    await page.setViewportSize({ width, height });
    await page.goto('/');
    await settled(page, 1, landscape ? '.m-landscape' : '.m-layout');
    await expectPhoneSheet(page, landscape);
    await page.getByRole('button', { name: 'Restore CW CONSOLE' }).click();
    await expect(page.getByRole('button', { name: 'Restore ASSISTANT' })).toBeVisible();
    await expectPhoneSheet(page, landscape);
  });
}

test('700×800 keeps both desktop panels stacked, then switches live to one phone sheet', async ({ page }) => {
  let send: ((frame: unknown) => void) | undefined;
  await prepareExtensionPage(page, {
    extensions: EXTENSIONS, contentHeight: 1200, onControl: (control) => { send = control; },
    layout: { version: 1, extensions: {
      assistant: { mode: 'dock-left' }, 'cw-console': { mode: 'dock-right' },
    } },
  });
  const panels = page.locator(openPanel);
  await page.setViewportSize({ width: 700, height: 800 });
  await page.goto('/');
  // The spectrum toolbar carries the same face class once it has mounted.
  await expect(page.locator('.radio-layout.desktop-control-face')).toBeVisible();
  await expect(panels).toHaveCount(2);
  await expect.poll(() => panels.evaluateAll(([first, second]) => {
    const a = first.getBoundingClientRect();
    const b = second.getBoundingClientRect();
    return a.height > 0 && b.height > 0 && a.bottom <= b.top;
  })).toBe(true);

  await page.setViewportSize({ width: 700, height: 390 });
  await settled(page, 1, '.m-landscape');
  await expectPhoneSheet(page, true);
  const before = (await panels.boundingBox())!;
  await expect.poll(() => !!send).toBe(true);
  send!({ type: 'event', name: 'audio_session', data: { state: 'recovering' } });
  await expect(page.getByTestId('rx-audio-restoring')).toBeVisible();
  await expect.poll(async () => (await panels.boundingBox())!.y).toBeGreaterThan(before.y);
  await expectPhoneSheet(page, true);
  send!({ type: 'event', name: 'audio_session', data: { state: 'rx_only' } });
  await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);
  await expect.poll(async () => (await panels.boundingBox())!.y).toBeCloseTo(before.y, 0);
  await page.evaluate(async () => {
    if (document.fullscreenElement) await document.exitFullscreen();
  });
  await page.setViewportSize({ width: 700, height: 800 });
  await expect(panels).toHaveCount(2);
});

test('collapsed pills stay in one row on a narrow phone (MOR-6398)', async ({ page }) => {
  await prepareExtensionPage(page, {
    extensions: [...EXTENSIONS,
      { id: 'extra', entry: '/ext/extra.js', mount: 'floating-overlay', title: 'EXTRA LONG CONSOLE TITLE FOR OVERFLOW' }],
    layout: {
      version: 1,
      extensions: {
        assistant: { mode: 'collapsed' },
        'cw-console': { mode: 'collapsed' },
        extra: { mode: 'collapsed' },
      },
    },
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await settled(page, 3);

  // A wrapped second row would cover the bottom controls; extra pills
  // scroll inside the single row instead.
  const tops = await page.locator('.local-extension-pill').evaluateAll((pills) =>
    pills.map((pill) => pill.getBoundingClientRect().top));
  expect(tops).toHaveLength(3);
  for (const top of tops) {
    expect(top, 'every pill stays in the single row').toBeCloseTo(tops[0], 0);
  }
  const row = page.locator('.local-extension-pills');
  expect(await row.evaluate((element) => element.scrollWidth > element.clientWidth)).toBe(true);
  await page.getByRole('button', { name: /^Restore EXTRA/ }).click();
  await expect(page.getByRole('button', { name: /^Collapse EXTRA/ })).toBeVisible();
});

test('the landscape step picker opens above an open panel (MOR-6398)', async ({ page }) => {
  await prepareExtensionPage(page, {
    extensions: EXTENSIONS,
    layout: {
      version: 1,
      extensions: {
        assistant: { mode: 'dock-right' },
        'cw-console': { mode: 'collapsed' },
      },
    },
    contentHeight: 1200,
  });
  await page.setViewportSize({ width: 844, height: 390 });
  await page.goto('/');
  await settled(page, 1, '.m-landscape');

  const step = page.locator('.m-ls-step-btn');
  const picker = page.locator('.m-ls-step-picker');
  const collapse = page.getByRole('button', { name: 'Collapse ASSISTANT' });
  await expectPhoneSheet(page, true);
  const box = (await page.locator(openPanel).boundingBox())!;
  const point = { x: box.x + 24, y: box.y + 24 };
  expect(await page.evaluate(({ x, y }) =>
    !!document.elementFromPoint(x, y)?.closest('.local-extension-panel'), point)).toBe(true);
  await step.tap();
  await expect(picker).toBeVisible();
  expect(await page.evaluate(({ x, y }) =>
    document.elementFromPoint(x, y)?.classList.contains('m-step-picker-backdrop'), point)).toBe(true);
  // MOR-7259: the first touch on UNKEY must reach it, not the open list's backdrop.
  const unkey = (await page.locator('.m-ls-unkey').boundingBox())!;
  expect(await page.evaluate(({ x, y }) => !!document.elementFromPoint(x, y)?.closest('.m-ls-unkey'),
    { x: unkey.x + unkey.width / 2, y: unkey.y + unkey.height / 2 })).toBe(true);
  await page.touchscreen.tap(point.x, point.y);
  await expect(picker).toHaveCount(0);
  await expect(collapse).toBeVisible();
  await step.click();
  await picker.locator('.m-step-option').last().click();
  await expect(picker).toHaveCount(0);
});

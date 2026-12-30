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

/* ── MOR-6398: an EXPANDED panel must not cover the PTT ───────────────────
   Portrait: the panel ends above the bottom bar, stays inside the viewport
   and scrolls inside itself, so the PTT centre hits PTT. Landscape has no
   `.m-tuning-strip`; the PTT lives in the top overlay bar (`.m-ls-ptt`),
   whose lower edge the layout publishes as `--m-ls-overlay-bottom` — the
   panel starts below it. */

type ExpandedClearance = {
  pttHitsPtt: boolean;
  hitHtml: string;
  panelTop: number;
  panelBottom: number;
  barEdge: number;
  viewportHeight: number;
  contentScrolls: boolean;
};

for (const { width, height, landscape, mode } of [
  { width: 390, height: 844, landscape: false, mode: 'floating' },
  { width: 390, height: 844, landscape: false, mode: 'dock-bottom' },
  { width: 844, height: 390, landscape: true, mode: 'floating' },
  { width: 700, height: 390, landscape: true, mode: 'dock-left' },
] as const) {
  test(`an expanded ${mode} panel leaves PTT clear at ${width}×${height} (MOR-6398)`, async ({ page }) => {
    await prepareExtensionPage(page, {
      extensions: EXTENSIONS,
      layout: {
        version: 1,
        extensions: {
          assistant: { mode },
          'cw-console': { mode: 'collapsed' },
        },
      },
      contentHeight: 1200,
    });
    await page.setViewportSize({ width, height });
    await page.goto('/');
    if (width < 761 && mode === 'floating') {
      await settled(page, 2, landscape ? '.m-landscape' : '.m-layout');
      await page.getByRole('button', { name: 'Restore ASSISTANT' }).click();
    }
    await settled(page, 1, landscape ? '.m-landscape' : '.m-layout');
    const panel = page.locator(`.local-extension-panel[data-local-extension-dock-mode="${mode}"]`);
    await expect(panel.locator('.local-extension-content > div')).toHaveCount(1);

    const measured = await panel.evaluate((panel, landscape): ExpandedClearance => {
      const pttSelector = landscape ? '.m-ls-ptt' : '.m-tuning-strip .ptt-fab';
      const ptt = document.querySelector(pttSelector);
      const bar = ptt?.closest(landscape ? '.m-ls-bar' : '.m-tuning-strip');
      if (!ptt || !bar) throw new Error('the phone PTT button or its bar is missing');
      const content = panel.querySelector('.local-extension-content');
      const pttRect = ptt.getBoundingClientRect();
      const hit = document.elementFromPoint(pttRect.left + pttRect.width / 2, pttRect.top + pttRect.height / 2);
      const panelRect = panel.getBoundingClientRect();
      const barRect = bar.getBoundingClientRect();
      return {
        pttHitsPtt: hit?.closest(pttSelector) === ptt,
        hitHtml: hit?.outerHTML.slice(0, 120) ?? String(hit),
        panelTop: panelRect.top,
        panelBottom: panelRect.bottom,
        barEdge: landscape ? barRect.bottom : barRect.top,
        viewportHeight: window.innerHeight,
        contentScrolls: content ? content.scrollHeight > content.clientHeight + 1 : false,
      };
    }, landscape);
    expect(measured.pttHitsPtt, `the PTT centre must hit PTT, hit ${measured.hitHtml}`).toBe(true);
    expect(measured.panelTop, 'the expanded panel starts above its allowed top edge')
      .toBeGreaterThanOrEqual(landscape ? measured.barEdge - 1 : 0);
    expect(measured.panelBottom, 'the expanded panel ends below its allowed bottom edge')
      .toBeLessThanOrEqual(landscape ? measured.viewportHeight : measured.barEdge + 1);
    expect(measured.contentScrolls, 'the tall extension content must scroll inside the panel').toBe(true);
  });
}

/* One panel at a time on the phone: a stored second open panel collapses,
   and restoring it collapses the first — no stacking, no cover over
   PTT/UNKEY (MOR-6398). */
test('only one phone panel stays open at a time at 700×390 (MOR-6398)', async ({ page }) => {
  await prepareExtensionPage(page, {
    extensions: EXTENSIONS,
    layout: {
      version: 1,
      extensions: {
        assistant: { mode: 'dock-left' },
        'cw-console': { mode: 'dock-right' },
      },
    },
    contentHeight: 1200,
  });
  await page.setViewportSize({ width: 700, height: 390 });
  await page.goto('/');
  await settled(page, 1, '.m-landscape');

  const open = page.locator('.local-extension-panel:not(.local-extension-panel--collapsed)');
  await expect(open).toHaveCount(1);
  await expect(open.locator('.local-extension-content > div')).toHaveCount(1);

  const measured = await open.evaluate((panel) => {
    const ptt = document.querySelector('.m-ls-ptt');
    const bar = ptt?.closest('.m-ls-bar');
    if (!ptt || !bar) throw new Error('the phone PTT button or its bar is missing');
    const content = panel.querySelector('.local-extension-content');
    const pttRect = ptt.getBoundingClientRect();
    const hit = document.elementFromPoint(pttRect.left + pttRect.width / 2, pttRect.top + pttRect.height / 2);
    const panelRect = panel.getBoundingClientRect();
    const barRect = bar.getBoundingClientRect();
    return {
      pttHitsPtt: hit?.closest('.m-ls-ptt') === ptt,
      hitHtml: hit?.outerHTML.slice(0, 120) ?? String(hit),
      panelTop: panelRect.top,
      panelBottom: panelRect.bottom,
      barEdge: barRect.bottom,
      viewportHeight: window.innerHeight,
      contentScrolls: content ? content.scrollHeight > content.clientHeight + 1 : false,
    };
  });
  expect(measured.pttHitsPtt, `the PTT centre must hit PTT, hit ${measured.hitHtml}`).toBe(true);
  expect(measured.panelTop, 'the expanded panel starts below the landscape bar')
    .toBeGreaterThanOrEqual(measured.barEdge - 1);
  expect(measured.panelBottom, 'the expanded panel ends inside the viewport')
    .toBeLessThanOrEqual(measured.viewportHeight + 1);
  expect(measured.contentScrolls, 'the tall extension content must scroll inside the panel').toBe(true);

  // Restoring the collapsed panel collapses the open one.
  await page.getByRole('button', { name: 'Restore CW CONSOLE' }).click();
  await expect(page.locator('.local-extension-panel:not(.local-extension-panel--collapsed)')).toHaveCount(1);
  await expect(page.locator(
    '.local-extension-panel[data-local-extension-dock-mode="dock-right"]:not(.local-extension-panel--collapsed)',
  )).toHaveCount(1);
  await expect(page.getByRole('button', { name: 'Restore ASSISTANT' })).toBeVisible();
  const again = await page.evaluate(() => {
    const ptt = document.querySelector('.m-ls-ptt')!;
    const pttRect = ptt.getBoundingClientRect();
    const hit = document.elementFromPoint(pttRect.left + pttRect.width / 2, pttRect.top + pttRect.height / 2);
    return hit?.closest('.m-ls-ptt') === ptt;
  });
  expect(again, 'the PTT centre must still hit PTT after the switch').toBe(true);
});

test('a stored phone position over the landscape bar is ignored; the pills stay short (MOR-6398)', async ({ page }) => {
  await prepareExtensionPage(page, {
    extensions: EXTENSIONS,
    layout: {
      version: 2,
      extensions: {
        assistant: { mode: 'floating', position: { x: 420, y: 0 } },
        'cw-console': { mode: 'collapsed' },
      },
    },
  });
  await page.setViewportSize({ width: 844, height: 390 });
  await page.goto('/');
  await settled(page, 1, '.m-landscape');

  // Phones take the single sheet: no free placement, no side dock.
  const panel = page.locator('.local-extension-panel');
  await expect(panel).toBeVisible();
  await expect(panel).not.toHaveClass(/local-extension-panel--free/);
  const panelBox = (await panel.boundingBox())!;
  const barBox = (await page.locator('.m-ls-bar').boundingBox())!;
  expect(panelBox.y, 'the sheet starts below the bar').toBeGreaterThanOrEqual(barBox.y + barBox.height - 1);
  expect(panelBox.y + panelBox.height, 'the sheet ends inside the viewport').toBeLessThanOrEqual(390);
  const pillBox = (await page.locator('.local-extension-pill').boundingBox())!;
  expect(pillBox.height, 'the collapsed pill is stretched').toBeLessThan(60);
  // The host itself takes no pointer: taps between the panel and the pills
  // reach the scope behind them.
  await expect(page.locator('.local-extension-host')).toHaveCSS('pointer-events', 'none');
  const gap = await page.evaluate((box: { x: number; y: number }) => {
    // Left of the sheet, below the bar: scope, not a panel.
    const hit = document.elementFromPoint(box.x / 2, box.y + 50);
    return {
      hitHtml: hit instanceof Element ? (hit.outerHTML ?? '').slice(0, 120) : String(hit),
      onPanel: hit instanceof Element
        && hit.closest('.local-extension-panel, .local-extension-pill') !== null,
    };
  }, { x: panelBox.x, y: panelBox.y });
  expect(gap.onPanel, `the scope left of the panel stays tappable, hit ${gap.hitHtml}`).toBe(false);
});

test('collapsed pills stay in one row on a narrow phone (MOR-6398)', async ({ page }) => {
  await prepareExtensionPage(page, {
    extensions: [...EXTENSIONS,
      { id: 'extra', entry: '/ext/extra.js', mount: 'floating-overlay', title: 'EXTRA LONG CONSOLE' }],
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
  const pttHitsPtt = await page.evaluate(() => {
    const ptt = document.querySelector<HTMLElement>('.m-tuning-strip .ptt-fab');
    if (!ptt) throw new Error('the .ptt-fab button is missing');
    const pttRect = ptt.getBoundingClientRect();
    const hit = document.elementFromPoint(pttRect.left + pttRect.width / 2, pttRect.top + pttRect.height / 2);
    return hit instanceof Element && hit.closest('.ptt-fab') === ptt;
  });
  expect(pttHitsPtt, 'the PTT centre must hit PTT').toBe(true);
});

test('the landscape step picker opens above an open panel (MOR-6398)', async ({ page }) => {
  await prepareExtensionPage(page, {
    extensions: EXTENSIONS,
    layout: {
      version: 1,
      extensions: {
        assistant: { mode: 'floating' },
        'cw-console': { mode: 'collapsed' },
      },
    },
    contentHeight: 1200,
  });
  await page.setViewportSize({ width: 844, height: 390 });
  await page.goto('/');
  await settled(page, 1, '.m-landscape');

  await page.locator('.m-ls-step-btn').click();
  const lastStep = page.locator('.m-ls-step-picker .m-step-option').last();
  await expect(lastStep).toBeVisible();
  const box = (await lastStep.boundingBox())!;
  const hit = await page.evaluate(({ x, y }: { x: number; y: number }) => {
    const element = document.elementFromPoint(x, y);
    return {
      hitHtml: element?.outerHTML.slice(0, 120) ?? String(element),
      onStep: !!element?.closest('.m-step-option'),
    };
  }, { x: box.x + box.width / 2, y: box.y + box.height / 2 });
  expect(hit.onStep, `the step option must take the tap, hit ${hit.hitHtml}`).toBe(true);
  await lastStep.click();
  await expect(page.locator('.m-ls-step-picker')).toHaveCount(0);
});

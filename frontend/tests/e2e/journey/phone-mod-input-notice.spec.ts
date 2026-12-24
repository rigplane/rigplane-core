import { expect, test, type Locator, type Page } from '@playwright/test';
import type { LocalExtensionManifest } from '../../../src/lib/local-extensions/manifest';
import { expectControlLink, simState, STATION_ORIGIN } from '../remote/station';
import { journeyPort, startJourneyServer, type JourneyServerHandle } from './server-process';
import enUS from '../../../src/lib/i18n/locales/en-US.json' with { type: 'json' };
import ruRU from '../../../src/lib/i18n/locales/ru-RU.json' with { type: 'json' };

/**
 * MOR-6531: the phone's MOD-input notice ("your voice from the web will not
 * be transmitted") was half transparent and lay over the filter and
 * LOCAL / LIVE / MUTE keys, so neither could be read.
 *
 * The real page against the Core IC-7610 LAN simulator, whose MOD input is
 * ACC: a real press on PTT brings the notice up. No radio, no transmission.
 * Checks are soft and the picture comes first, so a run on the old layout
 * reports every fault and still leaves its picture.
 */

const CATALOGS = { 'en-US': enUS, 'ru-RU': ruRU } as const;
// The longest source name of `MOD_INPUT_SOURCES` (src/lib/radio/mod-input.ts).
const LONGEST_SOURCE = 'MIC+ACC';

interface Box { x: number; y: number; width: number; height: number }

let station: JourneyServerHandle;
test.beforeAll(async () => {
  station = await startJourneyServer(journeyPort(18780), null, [], 'tests/e2e/remote_web_server.py');
});
test.afterAll(async () => {
  await station?.kill();
});

test.use({ permissions: ['microphone'] });

async function open(page: Page, locale: keyof typeof CATALOGS): Promise<void> {
  await page.addInitScript((language) => localStorage.setItem('rigplane.i18n.locale', language), locale);
  await page.goto(`${STATION_ORIGIN}/?ui=v2`, { waitUntil: 'domcontentloaded' });
  await expectControlLink();
  await page.evaluate(() => document.fonts.ready);
}

/** A real press and release of PTT; the notice stays after it. */
async function pressPtt(page: Page, ptt: Locator, notice: Locator): Promise<void> {
  await ptt.hover();
  await page.mouse.down();
  await expect(notice).toBeVisible();
  await expect.poll(async () => (await simState()).ptt_on).toBe(true);
  // The page itself shows the transmission, so every picture is of one scene.
  await expect(page.getByTestId('global-tx-indication')).toBeVisible();
  await page.mouse.up();
  await expect.poll(async () => (await simState()).ptt_on).toBe(false);
}

/** What the notice looks like and which controls of the page it lies over. */
async function inspect(page: Page) {
  return page.evaluate(() => {
    const notice = document.querySelector<HTMLElement>('[data-testid="mod-input-tx-warning"]')!;
    const rectOf = (el: Element) => {
      const { left, top, right, bottom } = el.getBoundingClientRect();
      return { left, top, right, bottom };
    };
    const own = rectOf(notice);
    // The part of a control the page really shows: a scroll area cuts it.
    const shown = (el: Element) => {
      const rect = rectOf(el);
      for (let box = el.parentElement; box; box = box.parentElement) {
        const style = getComputedStyle(box);
        if (style.display === 'contents' || (style.overflowX === 'visible' && style.overflowY === 'visible')) continue;
        const clip = rectOf(box);
        rect.left = Math.max(rect.left, clip.left);
        rect.top = Math.max(rect.top, clip.top);
        rect.right = Math.min(rect.right, clip.right);
        rect.bottom = Math.min(rect.bottom, clip.bottom);
      }
      return rect;
    };
    const covered: string[] = [];
    let controls = 0;
    for (const el of document.querySelectorAll('button, [role="button"], input, select, a[href]')) {
      if (notice.contains(el) || !el.checkVisibility({ visibilityProperty: true })) continue;
      const rect = shown(el);
      if (rect.right - rect.left < 1 || rect.bottom - rect.top < 1) continue;
      controls += 1;
      if (rect.left < own.right - 0.5 && own.left < rect.right - 0.5
        && rect.top < own.bottom - 0.5 && own.top < rect.bottom - 0.5) {
        covered.push((el.getAttribute('aria-label') ?? el.textContent ?? el.tagName).trim());
      }
    }
    // Opaque: the notice, or the box that places it, paints a full-alpha colour.
    let opaque = false;
    for (let el: HTMLElement | null = notice; el; el = el.parentElement) {
      const alpha = getComputedStyle(el).backgroundColor.match(/[\d.]+/g)?.[3] ?? '1';
      if (Number(alpha) === 1) { opaque = true; break; }
      if (el.classList.contains('m-mod-input-warning')) break;
    }
    // The text: every line inside the notice, and nothing lies over it.
    const text = notice.querySelector('.warning-text')!;
    const range = document.createRange();
    range.selectNodeContents(text);
    const textVisible = [...range.getClientRects()].every((line) => {
      const inside = line.left >= own.left && line.right <= own.right && line.top >= own.top
        && line.bottom <= own.bottom && line.left >= 0 && line.right <= innerWidth;
      return inside && [0.02, 0.5, 0.98].every((share) => {
        const hit = document.elementFromPoint(line.left + line.width * share, line.top + line.height / 2);
        return hit !== null && notice.contains(hit);
      });
    });
    return { covered, controls, opaque, textVisible };
  });
}

/** The control itself is under the finger at its centre. */
async function hittable(control: Locator): Promise<boolean> {
  return control.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return hit !== null && el.contains(hit);
  });
}

for (const { orientation, viewport, transmitKeys } of [
  { orientation: 'portrait', viewport: { width: 390, height: 844 }, transmitKeys: ['.ptt-fab'] },
  { orientation: 'landscape', viewport: { width: 844, height: 390 }, transmitKeys: ['.m-ls-ptt', '.m-ls-unkey'] },
] as const) for (const locale of ['en-US', 'ru-RU'] as const) {
  test.describe(`${orientation} ${viewport.width}x${viewport.height}, ${locale}`, () => {
    test.use({ viewport });

    test('the MOD-input notice is opaque, readable and covers no control', async ({ page }, testInfo) => {
      await open(page, locale);
      const notice = page.getByTestId('mod-input-tx-warning');
      const ptt = page.locator(transmitKeys[0]);
      await expect(ptt).toBeVisible();
      await expect(notice).toHaveCount(0);
      const boxes = async (): Promise<Box[]> => Promise.all(
        transmitKeys.map(async (selector) => (await page.locator(selector).boundingBox())!));
      const before = await boxes();

      await pressPtt(page, ptt, notice);
      const picture = `mod-notice-phone-${orientation}-${locale}`;
      const path = testInfo.outputPath(`${picture}.png`);
      await page.screenshot({ path });
      await testInfo.attach(picture, { path, contentType: 'image/png' });

      // One notice, never two (MOR-1245).
      await expect(notice).toHaveCount(1);
      const catalog = CATALOGS[locale];
      await expect(notice).toContainText(catalog['core.txGuard.modInputNotLan'].replace('{source}', 'ACC'));

      for (const source of ['ACC', LONGEST_SOURCE]) {
        await notice.locator('.warning-text').evaluate((el, value) => { el.textContent = value; },
          catalog['core.txGuard.modInputNotLan'].replace('{source}', source));
        const seen = await inspect(page);
        expect(seen.controls, `${source}: suspiciously few controls on the page`).toBeGreaterThanOrEqual(8);
        expect.soft(seen.covered, `${source}: the notice lies over controls`).toEqual([]);
        expect.soft(seen.opaque, `${source}: the page shows through the notice`).toBe(true);
        expect.soft(seen.textVisible, `${source}: the text is not fully visible`).toBe(true);
      }

      // The keys under the thumb neither moved nor went under the notice.
      expect.soft(await boxes(), 'PTT or UNKEY moved').toEqual(before);
      for (const selector of transmitKeys) {
        expect.soft(await hittable(page.locator(selector)), `${selector} is not under the finger`).toBe(true);
      }
      for (const id of ['mod-input-set-lan', 'mod-input-dismiss']) {
        expect.soft(await hittable(page.getByTestId(id)), `${id} is not under the finger`).toBe(true);
      }

      await page.getByTestId('mod-input-dismiss').click({ timeout: 10_000 });
      await expect(notice).toHaveCount(0);
    });
  });
}

// The TX settings sheet has its own PTT and shows no notice of its own
// (MOR-1245): the layout's one must be seen above the sheet.
test.describe('portrait 390x844, TX settings sheet open', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('a press on PTT in the sheet shows the one readable MOD-input notice', async ({ page }) => {
    await open(page, 'ru-RU');
    await page.locator('.m-chip[aria-controls="m-chip-panel-tx"]').click({ timeout: 10_000 });
    await page.locator('.m-tx-settings-btn').click({ timeout: 10_000 });
    const ptt = page.locator('.m-sheet .ptt-button');
    await expect(ptt).toBeVisible();
    const notice = page.getByTestId('mod-input-tx-warning');
    await pressPtt(page, ptt, notice);
    await expect(notice).toHaveCount(1);
    const seen = await inspect(page);
    expect(seen.opaque, 'the sheet shows through the notice').toBe(true);
    expect(seen.textVisible, 'the text is not fully visible').toBe(true);
    for (const control of [ptt, page.getByTestId('mod-input-set-lan'), page.getByTestId('mod-input-dismiss')]) {
      expect(await hittable(control)).toBe(true);
    }
  });
});

// The desktop app adds its own collapsed panels to the page: small buttons
// that float above the phone's bottom bar (MOR-6379), so above the notice too.
test.describe('portrait 390x844 with collapsed panels', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('a collapsed panel button and the MOD-input notice stay clear of each other', async ({ page }) => {
    const manifest: LocalExtensionManifest = {
      version: 1,
      host_api: '3.0',
      extensions: [{ id: 'panel', entry: '/ext/panel.js', mount: 'floating-overlay', title: 'PANEL' }],
    };
    await page.addInitScript(() => localStorage.setItem('rigplane:local-extension-dock-layout:v1',
      JSON.stringify({ version: 1, extensions: { panel: { mode: 'collapsed' } } })));
    await page.route((url) => url.pathname === '/', async (route) => {
      const response = await route.fetch();
      await route.fulfill({
        response,
        body: (await response.text()).replace('<head>', '<head><meta name="rigplane-local-supervisor">'),
      });
    });
    await page.route('**/api/local/v1/ui/manifest', (route) => route.fulfill({ json: manifest }));
    await page.route('**/ext/panel.js', (route) => route.fulfill({
      contentType: 'text/javascript',
      body: "window.rigplaneExtensionHost.register({ id: 'panel', title: 'PANEL', render: function () {} });",
    }));
    await open(page, 'en-US');
    const pill = page.locator('.local-extension-pill');
    await expect(pill).toBeVisible();
    const home = (await pill.boundingBox())!;

    const notice = page.getByTestId('mod-input-tx-warning');
    await pressPtt(page, page.locator('.ptt-fab'), notice);
    // Polled: the button follows the notice's measured height.
    await expect.poll(async () => (await inspect(page)).covered).toEqual([]);
    for (const control of [pill, page.getByTestId('mod-input-set-lan'), page.getByTestId('mod-input-dismiss')]) {
      expect(await hittable(control)).toBe(true);
    }
    await page.getByTestId('mod-input-dismiss').click({ timeout: 10_000 });
    await expect.poll(async () => pill.boundingBox()).toEqual(home);
  });
});

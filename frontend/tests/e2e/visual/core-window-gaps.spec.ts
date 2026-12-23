/**
 * MOR-6245 — measured button-spacing rules for the core windows (menus,
 * settings and sheets; the main radio window's layout is out of scope):
 *
 *   - at least 10 px between neighbouring buttons;
 *   - at least 14 px from a button to the card or section below it;
 *   - a control never sits flush (<= 1 px) against the edge of its card.
 *
 * Measured defects this pins (walker's numbers, this suite's assertions):
 *   1. desktop Settings: "Show device names" flush (0 px) against the
 *      TRANSMIT section card;
 *   2. Report-a-problem: Cancel / Generate preview 8 px apart;
 *   3. Theme menu: the "Default" / "Nixie Tube" VFO chips 6 px apart;
 *   4. phone setup sheet (390x844): ANT1/ANT2 4 px, ANT1/RX ANT 8 px,
 *      the Antenna heading to ANT1 9 px, buttons 1-2 px above the next
 *      section header;
 *   5. the walker's "-20 px overlap" between the CW section header and an
 *      OFF button: the CW panel is auto-collapsed outside CW modes, so its
 *      content is clipped away (`max-height: 0` + `overflow: hidden`) and
 *      the OFF button is not painted. This spec asserts exactly that: no
 *      *painted* pixel of any OFF button may cover the CW header. A clipped
 *      ghost rect is not a visible overlap and needs no spacing change.
 *
 * Every measurement runs in English AND Russian (labels move gaps). The
 * windows open through the fixtures harness this config already serves:
 * `skin-witness.html?skin=desktop-v2` mounts the full DesktopSkin/RadioLayout
 * chrome (StatusBar, Settings dialog, report dialog), `mobile-witness.html`
 * mounts MobileRadioLayout with the setup sheet.
 */
import { expect, test, type Locator, type Page } from '@playwright/test';

const DESKTOP_URL = '/fixtures/skin-witness.html?skin=desktop-v2&fixture=topology-2-main-sub&theme=v2';
const PHONE_URL = '/fixtures/mobile-witness.html?fixture=topology-2-main-sub--phone&theme=v2';
const DESKTOP = { width: 1280, height: 800 };
const PHONE = { width: 390, height: 844 };

/** Rule floors (owner, MOR-6245). */
const BUTTON_GAP = 10;
const SECTION_GAP = 14;
/** The audit's flush rule: <= 1 px to the container edge is "touches". */
const FLUSH = 1;

interface Box { x: number; y: number; width: number; height: number; right: number; bottom: number }

async function boxOf(locator: Locator, what: string): Promise<Box> {
  const box = await locator.boundingBox();
  expect(box, `${what}: element has no layout box`).not.toBeNull();
  return { ...(box as Omit<Box, 'right' | 'bottom'>),
    right: (box as Box).x + (box as Box).width, bottom: (box as Box).y + (box as Box).height };
}

/** The gap between two boxes along whichever axis they actually neighbour on. */
function gapBetween(a: Box, b: Box): { axis: 'x' | 'y'; gap: number } {
  const overlapY = Math.min(a.bottom, b.bottom) - Math.max(a.y, b.y);
  const overlapX = Math.min(a.right, b.right) - Math.max(a.x, b.x);
  if (overlapY >= overlapX) {
    return { axis: 'x', gap: a.right <= b.x ? b.x - a.right : a.x - b.right };
  }
  return { axis: 'y', gap: a.bottom <= b.y ? b.y - a.bottom : a.y - b.bottom };
}

/** Switch the mounted app's locale without persisting a user choice. */
async function applyLocale(page: Page, locale: 'en-US' | 'ru-RU'): Promise<void> {
  await page.evaluate(async (next) => {
    const storePath = '/src/lib/i18n/store.svelte.ts';
    const { _applyExternalLocale } = await import(/* @vite-ignore */ storePath);
    _applyExternalLocale(next);
  }, locale);
}

test('desktop windows: settings flush control, report footer, theme chips', async ({ page }) => {
  test.setTimeout(120_000);
  // "Show device names" renders only while the browser hides device labels.
  // Pin that state hermetically instead of depending on the host's audio
  // devices: one label-less audio input, exactly what Chromium returns for
  // enumerateDevices() before a microphone grant.
  await page.addInitScript(() => {
    const hiddenInput = {
      deviceId: '', groupId: '', kind: 'audioinput' as const, label: '',
      toJSON() { return { deviceId: '', groupId: '', kind: 'audioinput', label: '' }; },
    };
    const media = navigator.mediaDevices;
    if (!media) return;
    const real = media.enumerateDevices.bind(media);
    media.enumerateDevices = async () => [
      hiddenInput as MediaDeviceInfo,
      ...(await real()).filter((device) => device.kind !== 'audioinput'),
    ];
  });
  await page.setViewportSize(DESKTOP);
  await page.goto(DESKTOP_URL, { waitUntil: 'load' });
  await page.waitForSelector('body[data-harness-ready="true"]');

  const settings = page.locator('.settings-modal');
  const transmitCard = settings.locator('[data-panel-id="desktop-tx-audio"]');
  const showNames = page.getByTestId('tx-input-device-show-names');
  const themeButton = page.locator('.theme-picker button[title="Choose theme"]');
  const themeDropdown = page.locator('.theme-dropdown');
  const reportBackdrop = page.getByTestId('send-report-backdrop');

  for (const locale of ['en-US', 'ru-RU'] as const) {
    await applyLocale(page, locale);

    // ── Item 1: Settings — "Show device names" vs the TRANSMIT section card ──
    await page.locator('.settings-btn').click();
    await expect(settings).toBeVisible();
    if (locale === 'ru-RU') await expect(settings.locator('.settings-title')).toHaveText('НАСТРОЙКИ');
    const transmitHeader = transmitCard.locator('.panel-header');
    if ((await transmitHeader.getAttribute('aria-expanded')) === 'false') await transmitHeader.click();
    await expect(showNames).toBeVisible();
    await showNames.scrollIntoViewIfNeeded();
    const button = await boxOf(showNames, 'Show device names');
    const card = await boxOf(transmitCard, 'TRANSMIT section card');
    // The card's border sits between the content box and the card's outer
    // edge; distances here are to the card's outer edge, like the walker's.
    const sides = {
      left: button.x - card.x,
      right: card.right - button.right,
      bottom: card.bottom - button.bottom,
    };
    console.log(`MOR-6245 [${locale}] settings show-names gaps`, JSON.stringify(sides));
    expect(Math.min(sides.left, sides.right, sides.bottom),
      `[${locale}] "Show device names" sits flush against the TRANSMIT section edge`)
      .toBeGreaterThan(FLUSH);

    // ── Item 2: Report-a-problem — Cancel vs Generate preview ──
    await settings.locator('.settings-close').click();
    await expect(settings).toBeHidden();
    await page.locator('.report-btn').first().click();
    await expect(reportBackdrop).toBeVisible();
    const cancel = reportBackdrop.locator('.modal-footer .btn-secondary').first();
    const generate = reportBackdrop.getByTestId('btn-generate');
    const cancelBox = await boxOf(cancel, 'report Cancel');
    const generateBox = await boxOf(generate, 'report Generate preview');
    const footerGap = gapBetween(cancelBox, generateBox);
    console.log(`MOR-6245 [${locale}] report footer gap`, JSON.stringify(footerGap));
    expect(footerGap.gap,
      `[${locale}] Cancel / Generate preview must be >= ${BUTTON_GAP} px apart (was ${footerGap.gap.toFixed(1)} on the ${footerGap.axis} axis)`)
      .toBeGreaterThanOrEqual(BUTTON_GAP);
    await page.keyboard.press('Escape');
    await expect(reportBackdrop).toBeHidden();

    // ── Item 3: Theme menu — Default vs Nixie Tube chips ──
    await themeButton.click();
    await expect(themeDropdown).toBeVisible();
    // The chip labels are not localized; they are the same strings in RU.
    const defaultChip = themeDropdown.locator('.vfo-theme-btn', { hasText: 'Default' });
    const nixieChip = themeDropdown.locator('.vfo-theme-btn', { hasText: 'Nixie Tube' });
    const chipGap = gapBetween(await boxOf(defaultChip, 'Default chip'), await boxOf(nixieChip, 'Nixie Tube chip'));
    console.log(`MOR-6245 [${locale}] theme chip gap`, JSON.stringify(chipGap));
    expect(chipGap.gap,
      `[${locale}] theme chips must be >= ${BUTTON_GAP} px apart (was ${chipGap.gap.toFixed(1)} on the ${chipGap.axis} axis)`)
      .toBeGreaterThanOrEqual(BUTTON_GAP);
    // The theme dropdown has no Escape handler; its toggle button closes it.
    await themeButton.click();
    await expect(themeDropdown).toBeHidden();
  }
});

test('phone setup sheet: antenna section gaps and the CW/OFF overlap claim', async ({ page }) => {
  test.setTimeout(120_000);
  await page.setViewportSize(PHONE);
  await page.goto(PHONE_URL, { waitUntil: 'load' });
  await page.waitForSelector('body[data-harness-ready="true"]');

  const sheet = page.locator('.m-sheet-backdrop');
  const antennaCard = sheet.locator('[data-panel-id="m-antenna"]');
  const antennaHeader = antennaCard.locator('.panel-header');
  const ant1 = antennaCard.getByRole('button', { name: 'ANT1', exact: true });
  const ant2 = antennaCard.getByRole('button', { name: 'ANT2', exact: true });
  const rxAnt = antennaCard.getByRole('button', { name: 'RX ANT', exact: true });
  const cwCard = sheet.locator('[data-panel-id="m-cw"]');
  const cwHeader = cwCard.locator('.panel-header');

  for (const locale of ['en-US', 'ru-RU'] as const) {
    await applyLocale(page, locale);
    await page.locator('.m-settings-btn').click();
    await expect(sheet).toBeVisible();
    if (locale === 'ru-RU') await expect(antennaHeader).toContainText('Антенна');
    if ((await antennaHeader.getAttribute('aria-expanded')) === 'false') await antennaHeader.click();
    await expect(ant1).toBeVisible();

    // ── Item 4: ANT1/ANT2, ANT1/RX ANT, heading/ANT1, buttons/next section ──
    const ant1Box = await boxOf(ant1, 'ANT1');
    const ant2Box = await boxOf(ant2, 'ANT2');
    const rxAntBox = await boxOf(rxAnt, 'RX ANT');
    const headingBox = await boxOf(antennaHeader, 'Antenna heading');
    const cwHeaderBox = await boxOf(cwHeader, 'CW section header');
    const gaps = {
      'ANT1->ANT2': gapBetween(ant1Box, ant2Box),
      'ANT1->RX ANT': gapBetween(ant1Box, rxAntBox),
      'Antenna heading->ANT1': gapBetween(headingBox, ant1Box),
      'RX ANT->CW header': gapBetween(rxAntBox, cwHeaderBox),
    };
    console.log(`MOR-6245 [${locale}] setup sheet gaps`, JSON.stringify(gaps));
    expect(gaps['ANT1->ANT2'].gap,
      `[${locale}] ANT1/ANT2 must be >= ${BUTTON_GAP} px apart`).toBeGreaterThanOrEqual(BUTTON_GAP);
    expect(gaps['ANT1->RX ANT'].gap,
      `[${locale}] ANT1/RX ANT must be >= ${BUTTON_GAP} px apart`).toBeGreaterThanOrEqual(BUTTON_GAP);
    expect(gaps['Antenna heading->ANT1'].gap,
      `[${locale}] the Antenna heading and ANT1 are neighbouring buttons: >= ${BUTTON_GAP} px`)
      .toBeGreaterThanOrEqual(BUTTON_GAP);
    expect(gaps['RX ANT->CW header'].gap,
      `[${locale}] the antenna buttons must leave >= ${SECTION_GAP} px to the next section`)
      .toBeGreaterThanOrEqual(SECTION_GAP);

    // The setup-only top button (radio power), when rendered, is a button
    // directly above the first section card: the 14 px rule applies too.
    const power = sheet.locator('.m-radio-power');
    if (await power.count() > 0) {
      const powerBox = await boxOf(power, 'radio power');
      const firstCard = await boxOf(sheet.locator('.m-sheet-content .collapsible-panel').first(), 'first section card');
      const powerGap = firstCard.y - powerBox.bottom;
      console.log(`MOR-6245 [${locale}] power->first section gap ${powerGap.toFixed(1)}`);
      expect(powerGap,
        `[${locale}] the power button must leave >= ${SECTION_GAP} px to the first section`)
        .toBeGreaterThanOrEqual(SECTION_GAP);
    }

    // ── Item 5: the CW header vs an OFF button — only PAINTED pixels count ──
    // The fixture radio is in USB, so the CW panel auto-collapses and its
    // content (the break-in OFF button included) is clipped, not painted.
    // A rect-only walker reports that ghost as an overlap; this asserts what
    // the operator actually sees: no painted OFF pixel may cover the header.
    const overlap = await page.evaluate(() => {
      const sheetEl = document.querySelector('.m-sheet-backdrop');
      const cw = sheetEl?.querySelector('[data-panel-id="m-cw"]');
      const header = cw?.querySelector('.panel-header');
      if (!sheetEl || !cw || !header) return { error: 'CW header not found' } as const;
      const hr = header.getBoundingClientRect();
      const offs = [...sheetEl.querySelectorAll('button')]
        .filter((b) => (b.textContent ?? '').trim() === 'OFF');
      const paintedOverlap = (off: Element): number => {
        const r = off.getBoundingClientRect();
        const left = Math.max(r.left, hr.left), right = Math.min(r.right, hr.right);
        const top = Math.max(r.top, hr.top), bottom = Math.min(r.bottom, hr.bottom);
        if (right <= left || bottom <= top) return 0;
        let painted = 0;
        for (let i = 1; i <= 3; i++) {
          for (let j = 1; j <= 3; j++) {
            const hit = document.elementFromPoint(
              left + ((right - left) * i) / 4, top + ((bottom - top) * j) / 4);
            if (hit && (hit === off || off.contains(hit))) painted++;
          }
        }
        return painted;
      };
      return {
        cwCollapsed: cw.getAttribute('data-collapsed'),
        contentMaxHeight: getComputedStyle(cw.querySelector('.panel-content')!).maxHeight,
        offCount: offs.length,
        offRects: offs.map((off) => {
          const r = off.getBoundingClientRect();
          return { top: Math.round(r.top), height: Math.round(r.height), paintedHits: paintedOverlap(off) };
        }),
      } as const;
    });
    console.log(`MOR-6245 [${locale}] CW/OFF overlap probe`, JSON.stringify(overlap));
    expect('error' in overlap ? overlap.error : '').toBe('');
    if (!('error' in overlap)) {
      for (const rect of overlap.offRects) {
        expect(rect.paintedHits,
          `[${locale}] an OFF button paints over the CW section header`)
          .toBe(0);
      }
    }

    // BottomSheet dismisses on Escape only when the keydown reaches the
    // backdrop (it has tabindex=-1); give it the focus first.
    await sheet.focus();
    await page.keyboard.press('Escape');
    await expect(sheet).toBeHidden();
  }
});

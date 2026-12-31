import { expect, test, type Locator } from '@playwright/test';
import { expectControlLink, simState, STATION_ORIGIN, STATION_PORT, stubMicrophone } from '../remote/station';
import { startJourneyServer, type JourneyServerHandle } from './server-process';

// The LAN simulator starts with ACC selected. Keying with the browser
// microphone brings up the real preflight warning without touching a radio.
let station: JourneyServerHandle;
test.beforeAll(async () => {
  station = await startJourneyServer(STATION_PORT, null, [], 'tests/e2e/remote_web_server.py');
});
test.afterAll(async () => {
  await station?.kill();
});

async function center(button: Locator) {
  return button.evaluate((el) => {
    const { x, y, width, height } = el.getBoundingClientRect();
    return { x: x + width / 2, y: y + height / 2 };
  });
}

async function hitAtCenter(button: Locator) {
  return button.evaluate((el) => {
    const rect = el.getBoundingClientRect();
    return el.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
  });
}

for (const [layout, owner] of [
  ['default', '.desktop-controls-right'],
  ['left', '.desktop-controls-left'],
  ['bottom', '.standard-bottom-dock'],
  ['right last', '.desktop-controls-right'],
] as const) {
  test(`MOR-6737: KEY and UNKEY stay put through the MOD warning (${layout})`, async ({ page }) => {
    if (layout === 'right last') await page.setViewportSize({ width: 1440, height: 900 });
    await page.addInitScript((placement) => {
      if (placement === 'default') return;
      const right = [
        'semantic-rx-audio', 'semantic-memory', 'semantic-dsp', 'semantic-cw', 'semantic-tx-aux', 'audio-scope',
      ];
      if (placement === 'right last') right.push('semantic-rx-tx');
      else {
        const key = placement === 'left' ? 'rigplane:panel-order' : 'rigplane:bottom-panel-order';
        localStorage.setItem(key, JSON.stringify(['semantic-rx-tx']));
      }
      localStorage.setItem('rigplane:right-panel-order', JSON.stringify(right));
    }, layout);
    await stubMicrophone(page);
    await page.goto(`${STATION_ORIGIN}/?ui=v2`, { waitUntil: 'domcontentloaded' });
    await expectControlLink();
    const column = page.locator(owner);
    const key = column.getByTestId('rx-tx-key');
    const unkey = column.getByTestId('rx-tx-unkey');
    const positions = async () => ({ key: await center(key), unkey: await center(unkey) });
    const warning = page.getByTestId('mod-input-tx-warning');
    await expect(key).toBeEnabled();
    expect((await simState()).ptt_on).toBe(false);
    await expect(warning).toHaveCount(0);
    await page.evaluate(() => document.fonts.ready);

    // Reach the limit again with the banner up. A trailing in-flow banner
    // would shrink the scroll range on dismissal and clamp scrollTop.
    const scrollToEnd = async () => {
      const top = await column.evaluate((el) => {
        el.scrollTop = el.scrollHeight;
        return el.scrollTop;
      });
      expect(top).toBeGreaterThan(0);
    };
    if (layout === 'right last') await scrollToEnd();
    await expect(key).toBeInViewport({ ratio: 1 });
    await expect(unkey).toBeInViewport({ ratio: 1 });
    const before = await positions();

    await key.click();
    await expect.poll(async () => (await simState()).ptt_on).toBe(true);
    await expect(warning).toContainText('MOD input is ACC');
    const setLan = warning.getByTestId('mod-input-set-lan');
    await expect(setLan).toBeInViewport({ ratio: 1 });
    expect(await hitAtCenter(setLan)).toBe(true);
    expect(await hitAtCenter(unkey)).toBe(true);
    expect(await positions()).toEqual(before);

    if (layout === 'right last') await scrollToEnd();
    const shown = await positions();
    await warning.getByTestId('mod-input-dismiss').click();
    await expect(warning).toHaveCount(0);
    expect((await simState()).ptt_on).toBe(true);
    expect(await positions()).toEqual(shown);
    expect(shown).toEqual(before);

    // A locator click could follow a displaced button. Use the original point.
    await page.mouse.click(before.unkey.x, before.unkey.y);
    await expect.poll(async () => (await simState()).ptt_on).toBe(false);
  });
}

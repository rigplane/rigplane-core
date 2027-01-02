import { expect, test, type Locator, type Page } from '@playwright/test';
import { DEFAULT_WORKSPACE, readWorkspace, serializeWorkspace, type WorkspaceLayoutId } from '../../../src/presentation/workspace/contract';
import { WORKSPACE_STORAGE_KEY } from '../../../src/presentation/workspace/repository';
import controllerWire from '../../../../tests/fixtures/host-api-v3-wire.json' with { type: 'json' };
import { expectControlLink, simState, STATION_ORIGIN, STATION_PORT, stubMicrophone } from '../remote/station';
import { startJourneyServer, type JourneyServerHandle } from './server-process';

/**
 * MOR-7188 — the LCD transmit bar against the station simulator
 * (tests/e2e/remote_web_server.py, the remote rows' station): the moved
 * Key/Unkey authority keys and releases from the bar on `lcd-cockpit` and
 * `lcd-scope`, at 1440x900, 1100x800 and 640x640.
 *
 * One test and one fresh page per (layout, size). Every press goes to
 * viewport coordinates read off the button's own box after a hit test
 * (`elementFromPoint`), via `page.mouse` — never a locator click — so
 * nothing can scroll the button into view: a bar that needed scrolling
 * to be reached fails here. No fixed sleeps: readiness is the control
 * link and `expect.poll` on the simulator.
 */

let station: JourneyServerHandle;
test.beforeAll(async () => {
  station = await startJourneyServer(STATION_PORT, null, [], 'tests/e2e/remote_web_server.py');
});
test.afterAll(async () => {
  await station?.kill();
});

// The skins are workspace layout ids (presentation/workspace/contract.ts:
// LAYOUT_MANIFEST_ID). The seed goes through the typed workspace contract —
// validated by `readWorkspace`, serialized by `serializeWorkspace`, stored
// under the exported `WORKSPACE_STORAGE_KEY` — the same key the store reads.
// The saved order/visibility override of the control column proves a stored
// preference cannot move the Key authority back: `rxTx` orders first, yet
// the bar still owns the only Key/Unkey pair.
function workspaceJson(layout: WorkspaceLayoutId): string {
  const seeded = readWorkspace({
    ...DEFAULT_WORKSPACE,
    layout,
    visibleSurfaces: { 'control-column': ['vfo', 'rxTx'] },
    zoneOrder: { 'control-column': ['rxTx', 'vfo'] },
  });
  return JSON.stringify(serializeWorkspace(seeded));
}

async function seedWorkspaceLayout(page: Page, layout: WorkspaceLayoutId): Promise<void> {
  // MOR-6565: hidden layouts stay reachable in the production build only
  // with this opt-in (`HIDDEN_LAYOUT_OPT_IN_KEY` in host-ui.ts).
  await page.addInitScript(() => localStorage.setItem('rigplane:show-hidden-layouts', '1'));
  await page.addInitScript(
    ([key, value]) => window.localStorage.setItem(key, value),
    [WORKSPACE_STORAGE_KEY, workspaceJson(layout)],
  );
}

/** The button really is under its own centre — no overlay, no clipping. */
async function hitAtCenter(button: Locator): Promise<boolean> {
  return button.evaluate((el) => {
    const rect = el.getBoundingClientRect();
    const at = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
    return at !== null && el.contains(at);
  });
}

/**
 * Press at the button's viewport coordinates. The box is read, the centre
 * is hit-tested, and `page.mouse` presses that point — a locator click
 * would scroll the button into view first and hide a bar that sits
 * off-screen.
 */
async function pressAtCenter(page: Page, button: Locator): Promise<void> {
  const box = await button.boundingBox();
  expect(box, 'the button has a rendered box').not.toBeNull();
  const point = { x: box!.x + box!.width / 2, y: box!.y + box!.height / 2 };
  expect(await hitAtCenter(button), 'a press at the button centre hits the button').toBe(true);
  await page.mouse.click(point.x, point.y);
}

const LAYOUT_VARIANT = { 'lcd-cockpit': 'cockpit', 'lcd-scope': 'scope' } as const;

for (const layout of ['lcd-cockpit', 'lcd-scope'] as const) {
  for (const viewport of [{ width: 1440, height: 900 }, { width: 1100, height: 800 }, { width: 640, height: 640 }]) {
    test.describe(`${layout} at ${viewport.width}x${viewport.height}`, () => {
      test.use({ viewport });

      test('keys and unkeys from the transmit bar', async ({ page }) => {
        await seedWorkspaceLayout(page, layout);
        await stubMicrophone(page);
        await page.goto(`${STATION_ORIGIN}/?ui=v2`, { waitUntil: 'domcontentloaded' });
        await expectControlLink();
        await page.evaluate(() => document.fonts.ready);

        await expect(page.locator(`.lcd-slot[data-lcd-variant="${LAYOUT_VARIANT[layout]}"]`)).toBeVisible();
        const bar = page.getByTestId('lcd-tx-bar');
        await expect(bar, 'the transmit bar mounts').toBeVisible();
        await expect(page.getByTestId('rx-tx-key'), 'exactly one Key').toHaveCount(1);
        await expect(page.getByTestId('rx-tx-unkey'), 'exactly one Unkey').toHaveCount(1);
        const key = bar.getByTestId('rx-tx-key');
        const unkey = bar.getByTestId('rx-tx-unkey');
        await expect(key, 'Key renders in the bar').toBeVisible();
        await expect(unkey, 'Unkey renders in the bar').toBeVisible();
        for (const button of [key, unkey]) {
          expect(
            await button.evaluate((el) => el.scrollWidth <= el.clientWidth + 1),
            'the label is not clipped',
          ).toBe(true);
        }
        expect((await simState()).ptt_on, 'idle before the press').toBe(false);
        const journalBefore = (await simState()).ptt_transitions.length;

        await pressAtCenter(page, key);
        await expect.poll(async () => (await simState()).ptt_on, 'the server reports transmitting').toBe(true);
        await expect(bar.getByTestId('rx-tx-state'), 'the bar shows transmitting').toHaveAttribute(
          'data-rf',
          'transmitting',
          { timeout: 10_000 },
        );
        // Keying with the browser microphone against the ACC-selected
        // simulator raises the MOD-input warning; when it shows, exactly
        // one warning shows, and it shows inside the bar.
        if ((await page.getByTestId('mod-input-tx-warning').count()) > 0) {
          await expect(page.getByTestId('mod-input-tx-warning'), 'exactly one MOD warning').toHaveCount(1);
          await expect(bar.getByTestId('mod-input-tx-warning'), 'the MOD warning renders inside the bar').toHaveCount(1);
        }

        await pressAtCenter(page, unkey);
        await expect.poll(async () => (await simState()).ptt_on, 'the server reports receive').toBe(false);
        const journal = (await simState()).ptt_transitions;
        expect(journal.length - journalBefore, 'one key-on and one key-off').toBe(2);
        expect(journal.slice(-2).map(([, keyed]) => keyed)).toEqual([true, false]);
        await expect(bar.getByTestId('rx-tx-state'), 'the bar shows receive again').toHaveAttribute(
          'data-rf',
          'receiving',
          { timeout: 10_000 },
        );
      });
    });
  }
}

// The momentary hold: `ptt_style` is the controller's call
// (`controller-client.ts` reads it off `/api/v1/controller`), and the
// local-mode station advertising `momentary` is the
// `controllerStatusApiChannel` document the remote row replays for it.
test.describe('lcd-cockpit at 1100x800, momentary hold', () => {
  test.use({ viewport: { width: 1100, height: 800 } });

  test('a hold released outside the key returns to receive', async ({ page }) => {
    await seedWorkspaceLayout(page, 'lcd-cockpit');
    await page.route('**/api/v1/controller', async (route) => {
      if (route.request().method() !== 'GET') return route.continue();
      await route.fulfill({ json: controllerWire.controllerStatusApiChannel });
    });
    await stubMicrophone(page);
    await page.goto(`${STATION_ORIGIN}/?ui=v2`, { waitUntil: 'domcontentloaded' });
    await expectControlLink();
    await page.evaluate(() => document.fonts.ready);

    const bar = page.getByTestId('lcd-tx-bar');
    await expect(bar, 'the transmit bar mounts').toBeVisible();
    const key = bar.getByTestId('rx-tx-key');
    await expect(key.getByText('Hold to talk', { exact: true }), 'the hold style applies').toBeVisible();
    const box = await key.boundingBox();
    expect(box, 'the key has a rendered box').not.toBeNull();
    const point = { x: box!.x + box!.width / 2, y: box!.y + box!.height / 2 };
    expect(await hitAtCenter(key), 'a press at the key centre hits the key').toBe(true);
    const journalBefore = (await simState()).ptt_transitions.length;

    await page.mouse.move(point.x, point.y);
    await page.mouse.down();
    await expect.poll(async () => (await simState()).ptt_on, 'the hold keys the server').toBe(true);
    // Drag off the button, then let go: the hold ends on release wherever
    // the pointer is, so the server must be back in receive.
    await page.mouse.move(8, 8);
    await page.mouse.up();
    await expect.poll(async () => (await simState()).ptt_on, 'the server is back in receive').toBe(false);
    const journal = (await simState()).ptt_transitions;
    expect(journal.length - journalBefore, 'one key-on and one key-off').toBe(2);
    expect(journal.slice(-2).map(([, keyed]) => keyed)).toEqual([true, false]);
  });
});

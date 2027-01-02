import { expect, test, type Page } from '@playwright/test';
import { expectControlLink, simState, STATION_ORIGIN, STATION_PORT, stubMicrophone } from '../remote/station';
import { startJourneyServer, type JourneyServerHandle } from './server-process';

/**
 * MOR-7188 — the LCD transmit bar against the station simulator
 * (tests/e2e/remote_web_server.py, the remote rows' station): the moved
 * Key/Unkey authority keys and releases from the bar on `lcd-cockpit` and
 * `lcd-scope`. One press on Key, the simulator reports keyed and the bar
 * shows transmitting; one press on Unkey, the simulator reports receive.
 * No scrolling before either click: the bar must already be on screen.
 * No momentary-PTT and no unmount scenarios.
 */

let station: JourneyServerHandle;
test.beforeAll(async () => {
  station = await startJourneyServer(STATION_PORT, null, [], 'tests/e2e/remote_web_server.py');
});
test.afterAll(async () => {
  await station?.kill();
});

// The skins are workspace layout ids (presentation/workspace/contract.ts:
// LAYOUT_MANIFEST_ID), seeded through the workspace store's localStorage
// key — the same seeding link-loss-veil.spec.ts uses.
async function seedWorkspaceLayout(page: Page, layout: string): Promise<void> {
  // MOR-6565: hidden layouts stay reachable in the production build only
  // with this opt-in (`HIDDEN_LAYOUT_OPT_IN_KEY` in host-ui.ts).
  await page.addInitScript(() => localStorage.setItem('rigplane:show-hidden-layouts', '1'));
  await page.addInitScript(
    ([key, value]) => window.localStorage.setItem(key, value),
    [
      'rigplane:workspace',
      JSON.stringify({
        version: 2,
        layout,
        designLanguageBySkin: {},
        theme: 'default',
        density: 'comfortable',
        visibleSurfaces: {},
        zoneOrder: {},
        pinnedCommands: [],
      }),
    ],
  );
}

for (const skin of ['lcd-cockpit', 'lcd-scope'] as const) {
  test(`the LCD transmit bar keys and unkeys on ${skin}`, async ({ page }) => {
    await seedWorkspaceLayout(page, skin);
    await stubMicrophone(page);
    await page.goto(`${STATION_ORIGIN}/?ui=v2`, { waitUntil: 'domcontentloaded' });
    await expectControlLink();

    const bar = page.getByTestId('lcd-tx-bar');
    await expect(bar, 'the transmit bar mounts').toBeVisible();
    const key = bar.getByTestId('rx-tx-key');
    const unkey = bar.getByTestId('rx-tx-unkey');
    await expect(key, 'Key renders in the bar').toBeVisible();
    await expect(unkey, 'Unkey renders in the bar').toBeVisible();
    expect((await simState()).ptt_on, 'idle before the press').toBe(false);

    await key.click({ timeout: 10_000 });
    await expect.poll(async () => (await simState()).ptt_on, 'the server reports transmitting').toBe(true);
    await expect(bar.getByTestId('rx-tx-state'), 'the bar shows transmitting').toHaveAttribute(
      'data-rf',
      'transmitting',
    );

    await unkey.click({ timeout: 10_000 });
    await expect.poll(async () => (await simState()).ptt_on, 'the server reports receive').toBe(false);
  });
}

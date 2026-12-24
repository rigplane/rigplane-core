import { test, expect, type Page } from '@playwright/test';
import { fulfillControllerRoute, mockCapabilities, mockControllerHeartbeatAck, mockInfo, mockLocalControllerStatus, mockState } from './fixtures';
import type { Capabilities } from '../../../src/lib/types/capabilities';
import type { ServerState } from '../../../src/lib/types/state';
import type {
  LocalExtensionDescriptor,
  LocalExtensionManifest,
} from '../../../src/lib/local-extensions/manifest';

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
 */

const state = mockState satisfies ServerState;
const capabilities = mockCapabilities satisfies Capabilities;

const managedTransmit = {
  schemaVersion: 1, sampledAt: '2026-09-28T12:00:00.000Z',
  managedTransmit: { status: 'available', intent: { kind: 'rx' }, releaseRequired: false,
    lastError: null, lastActuation: null, abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null } },
  txObservation: { observedPtt: 'off' },
};

// Fakes built from the real manifest types (`manifest.ts`): the host only
// mounts same-origin entries it read from the manifest, then loads each
// entry script, which registers itself on the host API.
const EXTENSIONS: LocalExtensionDescriptor[] = [
  { id: 'assistant', entry: '/ext/assistant.js', mount: 'floating-overlay', title: 'ASSISTANT' },
  { id: 'cw-console', entry: '/ext/cw-console.js', mount: 'floating-overlay', title: 'CW CONSOLE' },
];

const manifest: LocalExtensionManifest = {
  version: 1,
  host_api: '3.0',
  extensions: EXTENSIONS,
};

// Saved collapsed choice, in the legacy v1 shape the host still reads
// (`dock-layout.ts`: v2 key first, then this v1 fallback).
const dockLayoutV1 = {
  version: 1,
  extensions: {
    assistant: { mode: 'collapsed' },
    'cw-console': { mode: 'collapsed' },
  },
};

test.use({ hasTouch: true, isMobile: true });

async function prepare(page: Page) {
  const writes: string[] = [];
  await page.addInitScript((layout) => {
    localStorage.setItem('rigplane:local-extension-dock-layout:v1', JSON.stringify(layout));
  }, dockLayoutV1);
  // MOR-2242: without the supervisor advertisement the host never fetches the
  // manifest. The real supervisor injects the tag into the served page.
  await page.route((url) => url.pathname === '/', async (route) => {
    const response = await route.fetch();
    const html = await response.text();
    if (!html.includes('<head>')) throw new Error('served page has no <head> to inject into');
    await route.fulfill({
      response,
      body: html.replace('<head>', '<head><meta name="rigplane-local-supervisor">'),
    });
  });
  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (request.method() !== 'GET') {
      // Controller session admission (MOR-3534: one local session per
      // browser, docs/api/web.md) is transport, not a radio write.
      if (pathname === '/api/v1/controller') return fulfillControllerRoute(route);
      // The local tuning-step preference is not a radio command (as in mobile-ptt-clearance).
      if (pathname !== '/api/local/v1/rc28/tuning-step') writes.push(`${request.method()} ${pathname}`);
      await route.fulfill({ status: 404, body: '{}' });
      return;
    }
    if (pathname === '/api/local/v1/ui/manifest') {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(manifest) });
      return;
    }
    const responses: Record<string, unknown> = {
      '/api/v1/state': state,
      '/api/v1/capabilities': capabilities,
      '/api/v1/managed-transmit': managedTransmit,
      '/api/v1/info': mockInfo,
      '/api/v1/controller': mockLocalControllerStatus,
    };
    await route.fulfill({ status: pathname.startsWith('/api/local/') ? 404 : 200,
      contentType: 'application/json', body: JSON.stringify(responses[pathname] ?? {}) });
  });
  await page.route('**/ext/*.js', async (route) => {
    const id = new URL(route.request().url()).pathname.split('/').pop()?.replace(/\.js$/, '') ?? 'unknown';
    const title = EXTENSIONS.find((extension) => extension.id === id)?.title ?? id;
    await route.fulfill({ status: 200, contentType: 'text/javascript',
      body: `window.rigplaneExtensionHost.register({ id: ${JSON.stringify(id)}, title: ${JSON.stringify(title)}, render: function () {} });` });
  });
  await page.routeWebSocket(/.*/, (socket) => {
    socket.onMessage((message) => {
      const frame = JSON.parse(String(message));
      // Real Core acks session heartbeats (`controller_authority.py:
      // heartbeat`); they are keepalive, not a radio command.
      if (frame.type === 'controller_heartbeat') {
        socket.send(JSON.stringify(mockControllerHeartbeatAck));
        return;
      }
      if (frame.type !== 'subscribe') writes.push(String(message));
    });
    if (new URL(socket.url()).pathname === '/api/v1/ws') {
      socket.send(JSON.stringify({ type: 'state_update', data: {
        ...state, type: 'full', data: state,
      } }));
    }
  });
  return writes;
}

async function settled(page: Page) {
  await expect(page.locator('.m-layout')).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  // Both extensions registered and rendered as collapsed pills.
  await expect(page.locator('.local-extension-pill')).toHaveCount(2);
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
  // The visible button is the panel section (border and rounded background);
  // the inner `.local-extension-pill` stays 32px even when the section is 180px.
  const pills = Array.from(document.querySelectorAll<HTMLElement>('.local-extension-panel--collapsed'));
  if (pills.length !== 2) throw new Error(`expected 2 collapsed panels, found ${pills.length}`);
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
  const writes = await prepare(page);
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
  await prepare(page);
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

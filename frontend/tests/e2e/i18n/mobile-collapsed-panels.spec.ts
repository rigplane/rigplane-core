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
 *
 * MOR-6398 — the pills then still covered the scroller's last row and the
 * step picker's lowest rows, and an EXPANDED panel opened over the bottom
 * bar / the landscape PTT bar. The later tests pin: the last scroller
 * control and the picker's lowest row end above the pills; an expanded
 * panel ends above the bar (portrait) or starts below the landscape
 * overlay bar, stays inside the viewport, scrolls inside itself, and the
 * PTT centre hits PTT.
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

// MOR-6398: one panel EXPANDED (floating), one still collapsed.
const expandedLayoutV1 = {
  version: 1,
  extensions: {
    assistant: { mode: 'floating' },
    'cw-console': { mode: 'collapsed' },
  },
};

test.use({ hasTouch: true, isMobile: true });

async function prepare(page: Page, layout: unknown = dockLayoutV1) {
  const writes: string[] = [];
  await page.addInitScript((saved) => {
    localStorage.setItem('rigplane:local-extension-dock-layout:v1', JSON.stringify(saved));
  }, layout);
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
    // The tall filler makes an EXPANDED panel reach its maximum height, the
    // way a real extension's content does; a collapsed panel never renders.
    await route.fulfill({ status: 200, contentType: 'text/javascript',
      body: `window.rigplaneExtensionHost.register({ id: ${JSON.stringify(id)}, title: ${JSON.stringify(title)}, render: function (container) { var fill = document.createElement('div'); fill.style.height = '1200px'; fill.textContent = ${JSON.stringify(title)} + ' filler'; container.appendChild(fill); } });` });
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

/* ── MOR-6398: the controls UNDER the collapsed pills ─────────────────────
   The collapsed pills hover 8px above the bottom bar (MOR-6379), but that
   band is exactly where the scroller's last row rests at full scroll and
   where the step picker's lowest rows open. While the pills show, the
   scroller and the picker get that band as bottom room, so every control
   scrolls/opens clear of the pills. No pills, no room: the rules are gated
   on a `.local-extension-panel--collapsed` element existing, so a phone
   without extension panels keeps its exact layout. */

test('collapsed pills leave the last scroller row and the step picker reachable (MOR-6398)', async ({ page }) => {
  await prepare(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await settled(page);

  // Scroller: at full scroll its last control must rest above the pills.
  // (page.evaluate serializes the function — the pill band is measured inline.)
  const scroller = await page.evaluate(() => {
    const content = document.querySelector<HTMLElement>('.m-content');
    if (!content) throw new Error('the .m-content scroller is missing');
    content.scrollTop = content.scrollHeight;
    const contentRect = content.getBoundingClientRect();
    const pills = Array.from(document.querySelectorAll<HTMLElement>('.local-extension-panel--collapsed'));
    if (pills.length === 0) throw new Error('expected collapsed pills');
    const pillTop = Math.min(...pills.map((pill) => pill.getBoundingClientRect().top));
    const visible = Array.from(content.querySelectorAll<HTMLElement>('button'))
      .map((button) => ({ label: (button.textContent ?? '').trim().replace(/\s+/g, ' ').slice(0, 40), rect: button.getBoundingClientRect() }))
      .filter(({ rect }) => rect.height > 0 && rect.top < contentRect.bottom && rect.bottom > contentRect.top);
    if (visible.length === 0) throw new Error('no visible buttons in the scroller');
    const last = visible.reduce((lowest, item) => (item.rect.bottom > lowest.rect.bottom ? item : lowest));
    return {
      scrollable: content.scrollHeight > content.clientHeight + 1,
      lastBottom: last.rect.bottom,
      lastLabel: last.label,
      pillTop,
    };
  });
  expect(scroller.scrollable, 'the scroller must scroll for this check to mean anything').toBe(true);
  expect(scroller.lastBottom,
    `the last scroller control "${scroller.lastLabel}" ends at ${scroller.lastBottom.toFixed(1)}, `
    + `under the collapsed pills (top ${scroller.pillTop.toFixed(1)}) — it can never scroll above them`)
    .toBeLessThanOrEqual(scroller.pillTop + 1);

  // Step picker: open it; its lowest row must end above the pills too.
  await page.locator('.m-tune-step').click();
  await expect(page.locator('.m-step-option').first()).toBeVisible();
  const picker = await page.evaluate(() => {
    const options = Array.from(document.querySelectorAll<HTMLElement>('.m-step-option'));
    if (options.length === 0) throw new Error('the step picker did not open');
    const pills = Array.from(document.querySelectorAll<HTMLElement>('.local-extension-panel--collapsed'));
    if (pills.length === 0) throw new Error('expected collapsed pills');
    const pillTop = Math.min(...pills.map((pill) => pill.getBoundingClientRect().top));
    const bottoms = options.map((option) => option.getBoundingClientRect().bottom);
    return { lastBottom: Math.max(...bottoms), count: options.length, pillTop };
  });
  expect(picker.lastBottom,
    `the step picker's lowest of ${picker.count} rows ends at ${picker.lastBottom.toFixed(1)}, `
    + `under the collapsed pills (top ${picker.pillTop.toFixed(1)})`)
    .toBeLessThanOrEqual(picker.pillTop + 1);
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

test('an expanded panel ends above the phone bottom bar; PTT stays hittable (MOR-6398)', async ({ page }) => {
  await prepare(page, expandedLayoutV1);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await settled(page, 1);

  const measured = await page.evaluate((): ExpandedClearance => {
    const ptt = document.querySelector<HTMLElement>('.m-tuning-strip .ptt-fab');
    if (!ptt) throw new Error('the .ptt-fab button is missing');
    const strip = document.querySelector<HTMLElement>('.m-tuning-strip');
    if (!strip) throw new Error('the .m-tuning-strip bar is missing');
    const panel = document.querySelector<HTMLElement>('.local-extension-panel:not(.local-extension-panel--collapsed)');
    if (!panel) throw new Error('no expanded panel is mounted');
    const content = panel.querySelector<HTMLElement>('.local-extension-content');
    const pttRect = ptt.getBoundingClientRect();
    const hit = document.elementFromPoint(pttRect.left + pttRect.width / 2, pttRect.top + pttRect.height / 2);
    const panelRect = panel.getBoundingClientRect();
    return {
      pttHitsPtt: hit instanceof Element && hit.closest('.ptt-fab') !== null,
      hitHtml: hit instanceof Element ? (hit.outerHTML ?? '').slice(0, 120) : String(hit),
      panelTop: panelRect.top,
      panelBottom: panelRect.bottom,
      barEdge: strip.getBoundingClientRect().top,
      viewportHeight: window.innerHeight,
      contentScrolls: content ? content.scrollHeight > content.clientHeight + 1 : false,
    };
  });
  expect(measured.pttHitsPtt, `the PTT centre must hit PTT with a panel expanded, hit ${measured.hitHtml}`).toBe(true);
  expect(measured.panelBottom,
    `the expanded panel ends at ${measured.panelBottom.toFixed(1)}, over the bar (top ${measured.barEdge.toFixed(1)})`)
    .toBeLessThanOrEqual(measured.barEdge + 1);
  expect(measured.panelTop, `the panel starts at ${measured.panelTop.toFixed(1)}, above the viewport`).toBeGreaterThanOrEqual(0);
  expect(measured.panelBottom,
    `the panel ends at ${measured.panelBottom.toFixed(1)}, past the viewport (${measured.viewportHeight})`)
    .toBeLessThanOrEqual(measured.viewportHeight);
  expect(measured.contentScrolls, 'the tall extension content must scroll inside the panel').toBe(true);
});

test('an expanded panel starts below the landscape PTT bar (MOR-6398)', async ({ page }) => {
  await prepare(page, expandedLayoutV1);
  await page.setViewportSize({ width: 844, height: 390 });
  await page.goto('/');
  await settled(page, 1, '.m-landscape');

  const measured = await page.evaluate((): ExpandedClearance => {
    const ptt = document.querySelector<HTMLElement>('.m-ls-ptt');
    if (!ptt) throw new Error('the .m-ls-ptt button is missing');
    const bar = ptt.closest<HTMLElement>('.m-ls-bar');
    if (!bar) throw new Error('the .m-ls-bar bar is missing');
    const panel = document.querySelector<HTMLElement>('.local-extension-panel:not(.local-extension-panel--collapsed)');
    if (!panel) throw new Error('no expanded panel is mounted');
    const content = panel.querySelector<HTMLElement>('.local-extension-content');
    const pttRect = ptt.getBoundingClientRect();
    const hit = document.elementFromPoint(pttRect.left + pttRect.width / 2, pttRect.top + pttRect.height / 2);
    const panelRect = panel.getBoundingClientRect();
    return {
      pttHitsPtt: hit instanceof Element && hit.closest('.m-ls-ptt') !== null,
      hitHtml: hit instanceof Element ? (hit.outerHTML ?? '').slice(0, 120) : String(hit),
      panelTop: panelRect.top,
      panelBottom: panelRect.bottom,
      barEdge: bar.getBoundingClientRect().bottom,
      viewportHeight: window.innerHeight,
      contentScrolls: content ? content.scrollHeight > content.clientHeight + 1 : false,
    };
  });
  expect(measured.pttHitsPtt, `the landscape PTT centre must hit PTT with a panel expanded, hit ${measured.hitHtml}`).toBe(true);
  expect(measured.panelTop,
    `the expanded panel starts at ${measured.panelTop.toFixed(1)}, over the bar (bottom ${measured.barEdge.toFixed(1)})`)
    .toBeGreaterThanOrEqual(measured.barEdge - 1);
  expect(measured.panelBottom,
    `the panel ends at ${measured.panelBottom.toFixed(1)}, past the viewport (${measured.viewportHeight})`)
    .toBeLessThanOrEqual(measured.viewportHeight);
  expect(measured.contentScrolls, 'the tall extension content must scroll inside the panel').toBe(true);
});

test('a panel the user moved over the landscape PTT bar is held below it; the pills stay short (MOR-6398)', async ({ page }) => {
  await prepare(page, {
    version: 2,
    extensions: {
      assistant: { mode: 'floating', position: { x: 420, y: 0 } },
      'cw-console': { mode: 'collapsed' },
    },
  });
  await page.setViewportSize({ width: 844, height: 390 });
  await page.goto('/');
  await settled(page, 1, '.m-landscape');

  const panel = page.locator('.local-extension-panel--free');
  await expect(panel).toBeVisible();
  const panelBox = (await panel.boundingBox())!;
  const barBox = (await page.locator('.m-ls-bar').boundingBox())!;
  expect(panelBox.y, 'the moved panel starts over the bar').toBeGreaterThanOrEqual(barBox.y + barBox.height - 1);
  expect(panelBox.y + panelBox.height, 'the moved panel ends past the viewport').toBeLessThanOrEqual(390);
  const pillBox = (await page.locator('.local-extension-panel--collapsed').boundingBox())!;
  expect(pillBox.height, 'the collapsed pill is stretched').toBeLessThan(60);
});

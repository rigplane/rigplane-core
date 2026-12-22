import { test, expect, type Page, type TestInfo } from '@playwright/test';
import { readFileSync, writeFileSync } from 'node:fs';
import { fulfillControllerRoute, mockCapabilities, mockControllerHeartbeatAck, mockInfo, mockLocalControllerStatus, mockState } from './fixtures';
import bandPlanGoldens from '../../../src/components/spectrum/__tests__/fixtures/band-plan-responses.json' with { type: 'json' };
import type { Capabilities } from '../../../src/lib/types/capabilities';
import type { ServerState } from '../../../src/lib/types/state';

const workspace = { version: 1, layout: 'standard', designLanguage: 'studioline', theme: 'github-light' };
const { sub: _unusedSub, ...singleReceiverState } = mockState;
// MOR-2852: the meta row's BW/AGC/NB/NR chips are capability-gated
// (`radio-view-model-adapter.ts` deriveReceiverIndicators) and a KNOWN
// reading additionally requires observation evidence (`seen()`), so this
// spec states both locally: the four capability tags, and fresh
// `fieldStatus` entries for the `main.*` leaves the adapter reads — the
// same pattern `mobile-unread-smeter.spec.ts` uses for its S-meter leaf.
// The shared `./fixtures` mock deliberately declares neither: other specs
// in this pack must keep seeing the chips structurally absent.
// MOR-5172: the BW chip is a READ-side width fact and gates on the
// loader-derived `filter_width_readback` tag, which a real IC-7300 server
// serves beside the write-side `filter_width`; this spec states both.
function observedLeaf(leaf: string) {
  return {
    storePath: `main.${leaf}`, observed: true,
    freshness: 'fresh' as const, availability: 'available' as const,
    lastObservedMonotonic: 0,
  };
}
const state = {
  ...singleReceiverState,
  main: { ...mockState.main, freqHz: 14_035_720, mode: 'CW', filter: 3,
    filterWidth: 150, unselectedVfo: { freqHz: 14_332_000, mode: 'USB', filterNum: 1, dataMode: 0 } },
  fieldStatus: {
    'main.filterWidth': observedLeaf('filterWidth'),
    'main.agc': observedLeaf('agc'),
    'main.nb': observedLeaf('nb'),
    'main.nr': observedLeaf('nr'),
  },
} satisfies Omit<ServerState, 'sub'>;
const capabilities = { ...mockCapabilities, model: 'IC-7300', receivers: 1,
  vfoScheme: 'ab', vfoReadback: 'selected_unselected', audioTx: true, audioTxRoute: 'usb',
  audioTxRequiredModInputSource: null,
  capabilities: ['scope', 'audio', 'tx', 'filter_width', 'filter_width_readback', 'agc', 'nb', 'nr'] } satisfies Capabilities;
const managedTransmit = {
  schemaVersion: 1, sampledAt: '2026-09-05T02:00:21.182Z',
  managedTransmit: { status: 'available', intent: { kind: 'rx' }, releaseRequired: false,
    lastError: null, lastActuation: null, abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null } },
  txObservation: { observedPtt: 'off' },
};

// Optional private acceptance capture replays the original HTTP payloads unchanged.
const capture = process.env.RP_MOBILE_OBSERVED_CAPTURE
  ? JSON.parse(readFileSync(process.env.RP_MOBILE_OBSERVED_CAPTURE, 'utf8')).before : null;

test.use({ hasTouch: true, isMobile: true });

async function prepare(
  page: Page,
  stateOverride?: Omit<ServerState, 'sub'>,
  holdCapabilities?: Promise<void>,
) {
  const selectedState = capture?.state.body ?? stateOverride ?? state;
  const writes: string[] = [];
  await page.addInitScript((value) => {
    if (!localStorage.getItem('rigplane:workspace')) {
      localStorage.setItem('rigplane:workspace', JSON.stringify(value));
    }
    localStorage.setItem('rigplane.i18n.locale', 'en-US');
  }, workspace);
  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (request.method() !== 'GET') {
      // Controller session admission (MOR-3534: one local session per
      // browser, docs/api/web.md) is transport, not a radio write.
      if (pathname === '/api/v1/controller') return fulfillControllerRoute(route);
      // The local tuning-step preference is not a radio command, but is isolated too.
      if (pathname !== '/api/local/v1/rc28/tuning-step') writes.push(`${request.method()} ${pathname}`);
      await route.fulfill({ status: 404, body: '{}' });
      return;
    }
    // MOR-3754 negative control: optionally hold the capabilities response
    // until the test releases it, AFTER the settled()-only measurement point.
    if (pathname === '/api/v1/capabilities' && holdCapabilities) {
      await holdCapabilities;
    }
    const responses: Record<string, unknown> = {
      '/api/v1/state': selectedState,
      '/api/v1/capabilities': capture?.capabilities.body ?? capabilities,
      '/api/v1/managed-transmit': capture?.['managed-transmit'].body ?? managedTransmit,
      '/api/v1/info': mockInfo,
      '/api/v1/controller': mockLocalControllerStatus,
    };
    await route.fulfill({ status: pathname.startsWith('/api/local/') ? 404 : 200,
      contentType: 'application/json', body: JSON.stringify(responses[pathname] ?? {}) });
  });
  await page.routeWebSocket(/.*/, (socket) => {
    const scopeSubscriptions = new Set<string>();
    socket.onMessage((message) => {
      const frame = JSON.parse(String(message));
      // Real Core acks session heartbeats (`controller_authority.py:
      // heartbeat`); they are keepalive, not a radio command.
      if (frame.type === 'controller_heartbeat') {
        socket.send(JSON.stringify(mockControllerHeartbeatAck));
        return;
      }
      if (new URL(socket.url()).pathname === '/api/v1/scope') {
        const key = JSON.stringify([frame.sourceId, frame.receiver]);
        if (frame.type === 'subscribe') scopeSubscriptions.add(key);
        if (frame.type === 'unsubscribe') {
          // Scope demand retirement is transport, like subscribe; unmatched retirement still fails.
          expect(scopeSubscriptions.delete(key), 'scope unsubscribe requires an active subscription').toBe(true);
          return;
        }
      }
      if (frame.type !== 'subscribe') writes.push(String(message));
    });
    if (new URL(socket.url()).pathname === '/api/v1/ws') {
      socket.send(JSON.stringify({ type: 'state_update', data: {
        ...selectedState, type: 'full', data: selectedState,
      } }));
    }
  });
  return writes;
}

async function settled(page: Page) {
  await expect(page.locator('.m-layout, .m-landscape, .radio-layout')).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
}

// MOR-3754 (CI 4347): `settled()` pins layout and fonts only, but the meta
// facts are semantic output. The store commits radio state only after the
// asynchronous `/api/v1/capabilities` fetch lands and its generation matches
// (`ws-client.ts` `refreshCapabilities` gates `commitCurrentState` on
// `setCapabilities`), and the BW/AGC/NB/NR chips are capability- and
// observation-gated on top of that — so a one-shot measurement right after
// `settled()` can race the hydration and read an empty facts array. Wait for
// the row's semantic content — all four facts, with the KNOWN bandwidth
// reading — using expect polling only: no sleeps, no timeout changes.
async function metaFactsReady(page: Page) {
  const row = page.locator('.m-vfo-meta');
  await expect(row.locator('[data-indicator-fact]')).toHaveCount(4);
  await expect(row.locator('[data-indicator-fact="bandwidth"]')).toContainText(/BW \d+ Hz/);
}

async function themeSnapshot(page: Page) {
  return page.evaluate(() => ({
    theme: document.documentElement.dataset.theme,
    text: getComputedStyle(document.documentElement).getPropertyValue('--v2-text-primary').trim(),
    workspace: JSON.parse(localStorage.getItem('rigplane:workspace')!),
  }));
}

test('saved mobile theme survives cold entry, reload and desktop round trip', async ({ page }, info) => {
  const writes = await prepare(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await settled(page);
  for (const stage of ['cold', 'reload', 'desktop', 'warm-mobile', 'cold-again']) {
    if (stage === 'reload' || stage === 'cold-again') await page.reload();
    if (stage === 'desktop') await page.setViewportSize({ width: 1440, height: 1000 });
    if (stage === 'warm-mobile') await page.setViewportSize({ width: 390, height: 844 });
    await settled(page);
    const snapshot = await themeSnapshot(page);
    writeFileSync(info.outputPath(`${stage}.json`), JSON.stringify(snapshot, null, 2));
    await info.attach(stage, { body: JSON.stringify(snapshot), contentType: 'application/json' });
    expect.soft(snapshot.theme, stage).toBe('github-light');
    expect.soft(snapshot.text, stage).toBe('#1f2328');
    expect(snapshot.workspace).toMatchObject(workspace);
  }
  expect(writes).toEqual([]);
});

// MOR-2851 (owner, 2026-09-28): the phone draws NO toolbar above the panorama
// — its controls moved to the SCOPE chip tab. The phone stays minimal: one
// scroll container, and the receiver S-meter sits directly above the
// panorama. Measured against the iPhone 13 profile's portrait viewport.
test('no scope toolbar on the phone; the S-meter sits directly above the panorama (MOR-2851)', async ({ page }, info) => {
  const writes = await prepare(page);
  await page.setViewportSize({ width: 390, height: 664 });
  await page.goto('/');
  await settled(page);
  // `settled` only waits for the layout shell. Under CPU load the measurement
  // ran before the S-meter and the panorama mounted (S-meter bar 1 px high, no
  // `.spectrum-split-region`), so no element overflowed and `scrollers` was [].
  await expect(page.locator('.spectrum-split-region')).toBeVisible();
  await expect
    .poll(() => page.locator('.m-smeter-bar').evaluate((el) => el.getBoundingClientRect().height))
    .toBeGreaterThan(1);
  const geometry = await page.evaluate(() => {
    const scrollers: string[] = [];
    for (const el of Array.from(document.querySelectorAll<HTMLElement>('*'))) {
      if (el.scrollHeight <= el.clientHeight + 1) continue;
      const style = getComputedStyle(el);
      if (style.overflowY === 'auto' || style.overflowY === 'scroll') {
        scrollers.push(`${el.tagName.toLowerCase()}${el.classList[0] ? `.${el.classList[0]}` : ''}`);
      }
    }
    const doc = document.scrollingElement as HTMLElement;
    const bar = document.querySelector('.m-smeter-bar')?.getBoundingClientRect();
    const toolbar = document.querySelector('.spectrum-toolbar')?.getBoundingClientRect();
    const panorama = document.querySelector('.spectrum-split-region')?.getBoundingClientRect();
    const header = document.querySelector('.m-vfo-bar')?.getBoundingClientRect();
    return {
      documentScrolls: doc.scrollHeight > doc.clientHeight + 1,
      documentScrollHeight: doc.scrollHeight,
      documentClientHeight: doc.clientHeight,
      scrollers,
      bar: bar?.toJSON(),
      toolbar: toolbar?.toJSON(),
      panorama: panorama?.toJSON(),
      header: header?.toJSON(),
    };
  });
  writeFileSync(info.outputPath('mor-2851-geometry.json'), JSON.stringify(geometry, null, 2));
  await info.attach('geometry', { body: JSON.stringify(geometry), contentType: 'application/json' });
  // One scroll container: the document does not scroll, and exactly one
  // element — main.m-content — does.
  expect(geometry.documentScrolls).toBe(false);
  expect(geometry.scrollers).toEqual(['main.m-content']);
  // MOR-2851: no toolbar renders above the panorama at all.
  expect(geometry.toolbar).toBeUndefined();
  // The S-meter sits directly above the panorama, below the frequency header.
  expect(geometry.bar).toBeDefined();
  expect(geometry.panorama).toBeDefined();
  expect(geometry.header).toBeDefined();
  expect(geometry.bar!.bottom).toBeLessThanOrEqual(geometry.panorama!.top);
  expect(geometry.header!.bottom).toBeLessThanOrEqual(geometry.bar!.top);
  expect(writes).toEqual([]);
});

// MOR-2852 — the meta row shows mode, filter, then BW/AGC/NB/NR chips, and at
// a 360 px wide phone the whole row must stay on ONE line with no fact clipped.
test('360 px portrait keeps the meta facts on one line, nothing clipped (MOR-2852)', async ({ page }, info) => {
  const writes = await prepare(page);
  await page.setViewportSize({ width: 360, height: 844 });
  await page.goto('/');
  await settled(page);
  await metaFactsReady(page);
  const measured = await page.evaluate(() => {
    const row = document.querySelector<HTMLElement>('.m-vfo-meta');
    if (!row) throw new Error('the .m-vfo-meta row is missing');
    const facts = Array.from(row.querySelectorAll<HTMLElement>('[data-indicator-fact]'))
      .map((node) => ({
        fact: node.getAttribute('data-indicator-fact'),
        // MOR-2873: a real browser applies `text-transform` to `innerText`,
        // so this string pins each fact's rendered case (jsdom cannot).
        text: node.innerText.trim(),
        right: node.getBoundingClientRect().right,
        scrollW: node.scrollWidth,
        clientW: node.clientWidth,
      }));
    return {
      scrollW: row.scrollWidth,
      clientW: row.clientWidth,
      lineHeight: row.getBoundingClientRect().height,
      facts,
    };
  });
  writeFileSync(info.outputPath('mor-2852-meta.json'), JSON.stringify(measured, null, 2));
  await info.attach('meta', { body: JSON.stringify(measured), contentType: 'application/json' });
  expect(measured.scrollW).toBeLessThanOrEqual(measured.clientW + 1);
  expect(measured.facts.map((f) => f.fact)).toEqual(['bandwidth', 'agc', 'nb', 'nr']);
  // MOR-2873: the meta row is styled `text-transform: uppercase`, but the
  // filter-width unit must keep its source case: `… Hz`, not `… HZ`.
  // The width itself is scenario data (the local mock and the private
  // capture replay stage different values), so pin the case, not the
  // number. Only a real browser sees this — jsdom applies no CSS.
  expect(measured.facts.find((f) => f.fact === 'bandwidth')?.text).toMatch(/^BW \d+ Hz$/);
  for (const fact of measured.facts) {
    expect.soft(fact.right, `${fact.fact} in viewport`).toBeLessThanOrEqual(360);
    expect.soft(fact.scrollW, `${fact.fact} not clipped`).toBeLessThanOrEqual(fact.clientW + 1);
  }
  expect(writes).toEqual([]);
});

// MOR-3754 — deterministic negative control for the readiness race above
// (CI 4347, head 62e7a8d5: measured facts [] vs ['bandwidth','agc','nb','nr']).
// The capabilities response is held at the page boundary until the test
// releases it — no clocks anywhere. Layout settles and fonts load while the
// store still has no capabilities, so the OLD settled()-only measurement
// point provably runs before semantic readiness: the row is painted, the
// fact chips are structurally absent. Releasing the response then exercises
// the same `metaFactsReady` synchronization the fixed test uses, proving it
// waits past delayed hydration instead of measuring inside the race window.
test('delayed capability hydration still yields all four meta facts (MOR-3754)', async ({ page }, info) => {
  let releaseCapabilities!: () => void;
  const held = new Promise<void>((resolve) => { releaseCapabilities = resolve; });
  const writes = await prepare(page, undefined, held);
  await page.setViewportSize({ width: 360, height: 844 });
  await page.goto('/');
  await settled(page);
  const before = await page.evaluate(() => ({
    row: Boolean(document.querySelector('.m-vfo-meta')),
    facts: Array.from(document.querySelectorAll('.m-vfo-meta [data-indicator-fact]'))
      .map((node) => node.getAttribute('data-indicator-fact')),
  }));
  await info.attach('before-release', { body: JSON.stringify(before), contentType: 'application/json' });
  // The pre-fix measurement point (CI 4347 reproduced deterministically):
  // settled() has passed, yet the facts are semantically absent.
  expect(before.row).toBe(true);
  expect(before.facts).toEqual([]);
  releaseCapabilities();
  await metaFactsReady(page);
  const measured = await page.evaluate(() => ({
    facts: Array.from(document.querySelectorAll('.m-vfo-meta [data-indicator-fact]'))
      .map((node) => node.getAttribute('data-indicator-fact')),
    bandwidth: (document.querySelector('.m-vfo-meta [data-indicator-fact="bandwidth"]') as HTMLElement | null)
      ?.innerText.trim() ?? null,
  }));
  await info.attach('after-release', { body: JSON.stringify(measured), contentType: 'application/json' });
  expect(measured.facts).toEqual(['bandwidth', 'agc', 'nb', 'nr']);
  expect(measured.bandwidth).toMatch(/^BW \d+ Hz$/);
  expect(writes).toEqual([]);
});

// MOR-2816 (owner ruling 2026-09-28): the portrait VFO / RX-TX deck block is
// gone — no VFO or RX/TX surface, no KEY/UNKEY TRANSMITTER, no TX target
// line between the panorama and the chip row. The hoisted S-meter and the one
// scroller stay (pinned by the geometry test above).
async function checkPortraitMinimal(page: Page) {
  await expect(page.getByTestId('vfo-surface')).toHaveCount(0);
  await expect(page.getByTestId('rx-tx-surface')).toHaveCount(0);
  await expect(page.locator('[data-testid="rx-tx-key"], [data-testid="rx-tx-unkey"]')).toHaveCount(0);
  await expect(page.getByText(/TX target/)).toHaveCount(0);
  await expect(page.locator('.m-smeter-bar')).toBeVisible();
  await expect(page.getByTestId('semantic-radio-surfaces')).toHaveCount(1);
}

// The only unkey left is the landscape strip's (MOR-2816). MOR-2347's pin
// still holds: landscape hosts exactly ONE SemanticRadioSurfaces in its
// spectrum slot and renders no deck surfaces there.
async function checkLandscapeUnkey(page: Page, info: TestInfo, stage: string) {
  const unkey = page.locator('.m-ls-unkey');
  await expect(unkey).toHaveCount(1);
  const hosted = page.locator('.m-ls-spectrum [data-testid="semantic-radio-surfaces"]');
  await expect(hosted).toHaveCount(1);
  await expect(hosted.getByTestId('rx-tx-surface')).toHaveCount(0);
  await expect(unkey).toBeEnabled();
  await page.locator('body').click({ position: { x: 1, y: 1 } });
  for (let index = 0; index < 100; index++) {
    await page.keyboard.press('Tab');
    if (await unkey.evaluate((el) => el === document.activeElement)) break;
  }
  await expect(unkey).toBeFocused();
  await page.screenshot({ path: info.outputPath(`${stage}.png`) });
  const geometry = await unkey.evaluate((el) => {
    const rect = el.getBoundingClientRect();
    const viewport = { width: innerWidth, height: innerHeight };
    const points = [[rect.x + rect.width / 2, rect.y + rect.height / 2],
      [rect.left + 10, rect.top + rect.height / 2], [rect.right - 10, rect.top + rect.height / 2]];
    return { rect: rect.toJSON(), viewport,
      hits: points.map(([x, y]) => el.contains(document.elementFromPoint(x, y))) };
  });
  writeFileSync(info.outputPath(`${stage}.json`), JSON.stringify(geometry, null, 2));
  await info.attach(stage, { body: JSON.stringify(geometry), contentType: 'application/json' });
  expect.soft(geometry.hits, stage).toEqual([true, true, true]);
  expect.soft(geometry.rect.left, stage).toBeGreaterThanOrEqual(0);
  expect.soft(geometry.rect.right, stage).toBeLessThanOrEqual(geometry.viewport.width);
}

// MOR-2816 (owner ruling 2026-09-28 00:27 EDT): every visible button in the
// PORTRAIT phone layout — chip tabs, chip panels, the spectrum toolbar, the
// tuning strip — carries a label of at least 16px, a touch height of at least
// 44px, and is not clipped. Glyph-only buttons keep a 44px hit area and a
// glyph of at least 16px. Landscape is measured but deliberately unchanged.
type ButtonAudit = {
  label: string;
  className: string;
  font: number;
  width: number;
  height: number;
  clipped: boolean;
  glyphs: { width: number; height: number }[];
};

function auditScript(): ButtonAudit[] {
  // MOR-2816: the audit walks EVERY phone root, not only the arrangement
  // roots — the floating MOD-input warning banner (.m-mod-input-warning)
  // and the PTT FAB button sit outside .m-layout/.m-landscape, so a single
  // root query never saw their buttons. The FAB root IS the button, so a
  // root that matches the selector set is audited itself.
  const roots = Array.from(document.querySelectorAll<HTMLElement>(
    '.m-layout, .m-landscape, .m-mod-input-warning, .ptt-fab',
  ));
  if (roots.length === 0) throw new Error('phone root not found');
  const audited: ButtonAudit[] = [];
  for (const root of roots) {
    const buttons = root.matches('button, [role="button"]')
      ? [root, ...Array.from(root.querySelectorAll<HTMLElement>('button, [role="button"]'))]
      : Array.from(root.querySelectorAll<HTMLElement>('button, [role="button"]'));
    for (const el of buttons) {
      const style = getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') continue;
      const rects = el.getClientRects();
      if (rects.length === 0) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width < 1 || rect.height < 1) continue;
      const text = (el.textContent ?? '').trim();
      const glyphs = Array.from(el.querySelectorAll('svg')).map((svg) => {
        const r = svg.getBoundingClientRect();
        return { width: r.width, height: r.height };
      });
      audited.push({
        label: text.slice(0, 24) || (glyphs.length ? '(glyph)' : '(empty)'),
        className: el.getAttribute('class')?.slice(0, 48) ?? '',
        font: parseFloat(style.fontSize),
        width: rect.width,
        height: rect.height,
        clipped: el.scrollWidth > el.clientWidth + 1,
        glyphs,
      });
    }
  }
  return audited;
}

function fontHistogram(buttons: ButtonAudit[]) {
  const histogram: Record<string, number> = {};
  for (const b of buttons) histogram[b.font] = (histogram[b.font] ?? 0) + 1;
  return histogram;
}

async function auditPortrait(page: Page, info: TestInfo, stage: string) {
  const buttons = await page.evaluate(auditScript);
  console.log(`MOR-2816 portrait ${stage} histogram: ${JSON.stringify(fontHistogram(buttons))}`);
  await info.attach(`portrait-${stage}-audit`, {
    body: JSON.stringify(buttons, null, 2), contentType: 'application/json',
  });
  expect(buttons.length, `${stage}: buttons found`).toBeGreaterThan(0);
  for (const b of buttons) {
    const name = `${stage} "${b.label}" (${b.className})`;
    expect.soft(b.font, `${name} font-size`).toBeGreaterThanOrEqual(16);
    expect.soft(b.height, `${name} height`).toBeGreaterThanOrEqual(44);
    expect.soft(b.clipped, `${name} clipped`).toBe(false);
    // Glyph-only buttons: the glyph itself keeps the 16px floor.
    if (!b.label || b.label === '(glyph)') {
      for (const g of b.glyphs) {
        expect.soft(g.width, `${name} glyph width`).toBeGreaterThanOrEqual(16);
        expect.soft(g.height, `${name} glyph height`).toBeGreaterThanOrEqual(16);
      }
    }
  }
}

test('portrait buttons carry 16px labels and 44px touch targets (MOR-2816)', async ({ page }, info) => {
  const writes = await prepare(page);
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-layout')).toBeVisible();
  // ESSENTIALS is the default active chip; audit it, then the RF chip panel,
  // then the MOR-2851 SCOPE chip panel (view keys + semantic scope controls).
  await auditPortrait(page, info, 'essentials');
  await page.getByRole('tab', { name: 'RF', exact: true }).click();
  await expect(page.locator('#m-chip-panel-rf')).toBeVisible();
  await auditPortrait(page, info, 'rf');
  await page.getByRole('tab', { name: 'SCOPE', exact: true }).click();
  await expect(page.locator('#m-chip-panel-scope')).toBeVisible();
  // MOR-2895: the desktop toolbar's radio-held row now lives in this tab —
  // the audit below must find and measure its keys, not only the four
  // screen keys. The mock radio declares no dual_rx, so MAIN/SUB stays
  // honestly absent; the mock leaves the scope leaves unread, so the row
  // renders unlit with empty reserved values.
  const scopePanel = page.locator('#m-chip-panel-scope');
  await expect(scopePanel.locator('[data-testid="scope-controls-surface"]')).toBeVisible();
  await expect(scopePanel.locator('[data-testid="scope-mode-row-0"]')).toBeVisible();
  await expect(scopePanel.locator('[data-testid="scope-mode-row-1"]')).toBeVisible();
  await expect(scopePanel.locator('[data-testid="scope-span"]')).toBeVisible();
  await expect(scopePanel.locator('[data-testid="scope-ref"]')).toBeVisible();
  await expect(scopePanel.locator('[data-testid="scope-hold"]')).toBeVisible();
  await expect(scopePanel.locator('[data-testid="scope-more"]')).toBeVisible();
  await auditPortrait(page, info, 'scope');
  expect(writes).toEqual([]);
});

// MOR-2987 (owner, 2026-09-28): the SCOPE tab's ⋯ menu was an anchored
// popover with bare-text options ("unclear what to press"). It is now a
// full-width BottomSheet: one labelled setting per row, pressable
// HardwareButton keys (selected lit cyan), toggles with labelled rows.
// The sheet is modal above the tuning strip (backdrop + higher z), inside
// the viewport, with no wrapping at 360 px. MOR-2895's popover pose is
// retired with the popover; the row controls it covered are pinned above.
const SCOPE_LEAVES = [
  'mode', 'edge', 'span', 'speed', 'hold', 'refDb', 'dual', 'receiver',
  'duringTx', 'centerType', 'vbwNarrow', 'rbw',
] as const;

function observedPath(path: string) {
  return {
    storePath: path, observed: true,
    freshness: 'fresh' as const, availability: 'available' as const,
    lastObservedMonotonic: 0,
  };
}

// Every `scopeControls` leaf observed (During TX and VBW narrow ON) so the
// sheet renders its full radio-held set with lit toggles to measure;
// `main.nb = true` lights the header's NB chip for the accent comparison.
const scopeReadState = {
  ...state,
  main: { ...state.main, nb: true },
  scopeControls: {
    receiver: 0, dual: false, mode: 0, span: 1, edge: 1, hold: true, refDb: -5,
    speed: 1, duringTx: true, centerType: 1, vbwNarrow: true, rbw: 1, fixedEdge: null,
  },
  fieldStatus: {
    ...state.fieldStatus,
    ...Object.fromEntries(SCOPE_LEAVES.map((leaf) => [`scopeControls.${leaf}`, observedPath(`scopeControls.${leaf}`)])),
  },
} satisfies Omit<ServerState, 'sub'>;

test('SCOPE ⋯ sheet: full-width modal with one setting per row and pressable keys (MOR-2987)', async ({ page }, info) => {
  const writes = await prepare(page, scopeReadState);
  for (const width of [375, 360]) {
    await page.setViewportSize({ width, height: 812 });
    await page.goto('/');
    await settled(page);
    await page.getByRole('tab', { name: 'SCOPE', exact: true }).click();
    await expect(page.locator('#m-chip-panel-scope')).toBeVisible();
    await page.getByTestId('scope-more').click();
    const sheet = page.getByTestId('scope-more-sheet');
    await expect(sheet).toBeVisible();
    await expect(page.getByTestId('scope-more-panel')).toHaveCount(0);
    const audit = await page.evaluate(() => {
      const sheetEl = document.querySelector<HTMLElement>('[data-testid="scope-more-sheet"]');
      const modal = sheetEl?.closest<HTMLElement>('.m-sheet');
      const backdrop = document.querySelector<HTMLElement>('.m-sheet-backdrop');
      const strip = document.querySelector<HTMLElement>('.m-tuning-strip');
      if (!sheetEl || !modal || !backdrop || !strip) {
        throw new Error('sheet, modal, backdrop or tuning strip not found');
      }
      // MOR-2987 correction 2: a key paints its background as a
      // `linear-gradient(...)` in `background-image`, so its own
      // `backgroundColor` computes to transparent black. The effective
      // background is the first usable layer: the key's own
      // `backgroundColor` when its alpha > 0, else the gradient stop
      // with the LOWEST contrast against the text, else the nearest
      // ancestor with an opaque `backgroundColor`. Colours may
      // serialize as `rgb()`/`rgba()` or `color(srgb …)`; anything
      // else throws instead of silently reading as black.
      const parseColor = (css: string): [number, number, number, number] => {
        const s = css.trim();
        const rgb = s.match(/^rgba?\(([^)]+)\)$/);
        if (rgb) {
          const [r, g, b, a] = rgb[1]!.split(',').map(Number);
          const alpha = a === undefined ? 1 : a;
          if ([r, g, b, alpha].some((v) => v === undefined || Number.isNaN(v!))) {
            throw new Error(`unparseable colour: ${css}`);
          }
          return [r!, g!, b!, alpha!];
        }
        const srgb = s.match(/^color\(\s*srgb\s+([^)]+)\)$/);
        if (srgb) {
          const [channels, alpha] = srgb[1]!.split('/').map((part) => part.trim());
          const [r, g, b] = channels!.split(/\s+/).map(Number);
          const a = alpha === undefined || alpha === '' ? 1 : Number(alpha);
          if ([r, g, b, a].some((v) => v === undefined || Number.isNaN(v!))) {
            throw new Error(`unparseable colour: ${css}`);
          }
          return [r! * 255, g! * 255, b! * 255, a!];
        }
        throw new Error(`unparseable colour: ${css}`);
      };
      const lum = (css: string): number => {
        const [r, g, b] = parseColor(css).slice(0, 3).map((v) => {
          const s = v / 255;
          return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
        });
        return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!;
      };
      const contrast = (fg: string, bg: string): number => {
        const [hi, lo] = [lum(fg), lum(bg)].sort((a, b) => b - a);
        return (hi! + 0.05) / (lo! + 0.05);
      };
      const effectiveBackground = (el: HTMLElement, fg: string): string => {
        const style = getComputedStyle(el);
        if (parseColor(style.backgroundColor)[3]! > 0) return style.backgroundColor;
        const stops = style.backgroundImage.match(/rgba?\([^)]+\)|color\(\s*srgb\s+[^)]+\)/g) ?? [];
        if (stops.length > 0) {
          return stops.reduce((worst, stop) =>
            (contrast(fg, stop) < contrast(fg, worst) ? stop : worst));
        }
        let ancestor = el.parentElement;
        while (ancestor) {
          const bg = getComputedStyle(ancestor).backgroundColor;
          if (parseColor(bg)[3]! > 0) return bg;
          ancestor = ancestor.parentElement;
        }
        throw new Error('no opaque background found for a sheet key');
      };
      const rows = [...sheetEl.querySelectorAll<HTMLElement>('.scope-sheet-row')].map((row) => {
        row.scrollIntoView({ block: 'nearest' });
        const label = row.querySelector<HTMLElement>('.scope-sheet-label');
        const keys = [...row.querySelectorAll<HTMLElement>('button')].map((el) => {
          const rect = el.getBoundingClientRect();
          const style = getComputedStyle(el);
          const fg = style.color;
          const bg = effectiveBackground(el, fg);
          return {
            testid: el.getAttribute('data-testid') ?? el.getAttribute('aria-label') ?? '',
            top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right,
            font: parseFloat(style.fontSize), height: rect.height,
            active: el.getAttribute('data-active'), surface: el.getAttribute('data-surface'),
            indicator: el.getAttribute('data-indicator-style'),
            color: el.getAttribute('data-indicator-color'),
            border: parseFloat(style.borderTopWidth),
            role: el.getAttribute('role'), checked: el.getAttribute('aria-checked'),
            fg, bg,
            disabled: (el as HTMLButtonElement).disabled === true,
            ariaDisabled: el.getAttribute('aria-disabled'),
            contrast: contrast(fg, bg),
          };
        });
        return {
          testid: row.getAttribute('data-testid') ?? '',
          label: label?.textContent ?? '',
          labelFont: label ? parseFloat(getComputedStyle(label).fontSize) : 0,
          tops: [...new Set(keys.map((k) => Math.round(k.top)))],
          keys,
        };
      });
      return {
        viewport: { width: innerWidth, height: innerHeight },
        sheet: modal.getBoundingClientRect().toJSON(),
        sheetZ: getComputedStyle(modal).zIndex,
        stripZ: getComputedStyle(strip).zIndex,
        backdrop: getComputedStyle(backdrop).backgroundColor,
        title: document.querySelector('.m-sheet-title')?.textContent ?? '',
        rows,
      };
    });
    writeFileSync(info.outputPath(`mor-2987-sheet-${width}.json`), JSON.stringify(audit, null, 2));
    await info.attach(`mor-2987-sheet-${width}`, { body: JSON.stringify(audit), contentType: 'application/json' });
    const stage = `${width} px`;
    // A full-width modal: edge to edge, inside the viewport, above the strip.
    expect(audit.title, `${stage}: sheet title`).toBe('SCOPE');
    expect(audit.sheet.left, `${stage}: sheet reaches the left edge`).toBeLessThanOrEqual(1);
    expect(audit.sheet.right, `${stage}: sheet reaches the right edge`)
      .toBeGreaterThanOrEqual(audit.viewport.width - 1);
    expect(audit.sheet.top, `${stage}: sheet top in viewport`).toBeGreaterThanOrEqual(0);
    expect(audit.sheet.bottom, `${stage}: sheet bottom in viewport`)
      .toBeLessThanOrEqual(audit.viewport.height);
    expect(Number(audit.sheetZ), `${stage}: sheet layers above the tuning strip`)
      .toBeGreaterThan(Number(audit.stripZ));
    expect(audit.backdrop, `${stage}: visible backdrop, not transparent`).not.toBe('rgba(0, 0, 0, 0)');
    expect(audit.rows.map((r) => [r.testid, r.label]), `${stage}: one labelled row per setting`).toEqual([
      ['scope-mode', 'Sweep mode'],
      ['scope-edge', 'Fixed edges'],
      ['scope-centerType', 'Centre on'],
      ['scope-rbw', 'Resolution bandwidth'],
      ['scope-speed', 'Sweep speed'],
      ['scope-hold-row', 'Freeze sweep'],
      ['scope-vbwNarrow-row', 'Narrow video filter'],
      ['scope-duringTx-row', 'Keep sweeping while transmitting'],
      ['scope-dual-row', 'Second receiver scope'],
    ]);
    // Inactive controls are exempt from the contrast floor; every skipped
    // key must really be disabled (pinned by the single assertion below).
    const skipped: string[] = [];
    for (const row of audit.rows) {
      const name = `${stage} ${row.testid}`;
      expect(row.label.length, `${name} labelled`).toBeGreaterThan(0);
      expect(row.labelFont, `${name} label distinct from 16px options`).toBeLessThan(16);
      expect(row.tops, `${name} every option shares one line box`).toHaveLength(1);
      expect(row.keys.length, `${name} has keys`).toBeGreaterThan(0);
      for (const key of row.keys) {
        const keyName = `${name} "${key.testid}"`;
        expect.soft(key.top, `${keyName} top in viewport`).toBeGreaterThanOrEqual(0);
        expect.soft(key.bottom, `${keyName} bottom in viewport`).toBeLessThanOrEqual(audit.viewport.height);
        expect.soft(key.left, `${keyName} left in viewport`).toBeGreaterThanOrEqual(0);
        expect.soft(key.right, `${keyName} right in viewport`).toBeLessThanOrEqual(audit.viewport.width);
        expect.soft(key.height, `${keyName} height`).toBeGreaterThanOrEqual(44);
        expect.soft(key.font, `${keyName} font-size`).toBeGreaterThanOrEqual(16);
        expect.soft(key.surface, `${keyName} hardware outline`).toBe('hardware');
        expect.soft(key.border, `${keyName} visible border`).toBeGreaterThan(0);
        if (key.active !== 'true') {
          if (key.disabled || key.ariaDisabled === 'true') {
            skipped.push(key.testid);
            continue;
          }
          expect.soft(key.contrast, `${keyName} unselected contrast (fg ${key.fg} on ${key.bg})`)
            .toBeGreaterThanOrEqual(4.5);
        }
      }
    }
    const skippedKeys = audit.rows.flatMap((r) => r.keys).filter((k) => skipped.includes(k.testid));
    expect(skippedKeys.every((k) => k.disabled || k.ariaDisabled === 'true'),
      `${stage}: every skipped key is really disabled`).toBe(true);
    // The All-modes grammar: selected keys lit cyan; toggles show their state.
    const byId = (id: string) => audit.rows.flatMap((r) => r.keys).find((k) => k.testid === id)!;
    expect(byId('scope-mode-0').active, `${stage}: CTR lit`).toBe('true');
    expect(byId('scope-mode-0').color, `${stage}: CTR cyan`).toBe('cyan');
    expect(byId('scope-mode-1').active, `${stage}: FIX unlit`).toBe('false');
    expect(byId('scope-duringTx-on').active, `${stage}: During TX on`).toBe('true');
    expect(byId('scope-duringTx-off').active, `${stage}: During TX off unlit`).toBe('false');
    for (const testid of ['scope-edge', 'scope-dual-row']) {
      const row = sheet.getByTestId(testid);
      for (const key of await row.locator('button').all()) await expect(key).toBeDisabled();
    }
    for (const key of await sheet.locator('button:enabled').all()) {
      await key.click({ trial: true });
    }

    // Exercise the scroll path at both widths with a shorter viewport.
    await page.setViewportSize({ width, height: 550 });
    const content = page.locator('.m-sheet-content').filter({ has: sheet });
    const finalRow = sheet.getByTestId('scope-dual-row');
    await content.evaluate((element) => { element.scrollTop = 0; });
    await finalRow.scrollIntoViewIfNeeded();
    await expect(finalRow).toBeInViewport({ ratio: 1 });
    expect(await content.evaluate((element) => element.scrollTop)).toBeGreaterThan(0);
    // Dismiss through the backdrop; opening the menu writes nothing.
    await page.locator('.m-sheet-backdrop').click({ position: { x: 10, y: 10 } });
    await expect(sheet).toHaveCount(0);
  }
  expect(writes).toEqual([]);
});

// MOR-2851 (owner, 2026-09-28): the scope toolbar is GONE from the portrait
// phone — its controls live in the SCOPE chip tab. Nothing renders above the
// panorama, which keeps at least 190 CSS px at 375x812.
test('portrait panorama keeps its box with no toolbar above it (MOR-2851)', async ({ page }, info) => {
  const writes = await prepare(page);
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-layout')).toBeVisible();
  await expect(page.locator('.m-layout .spectrum-toolbar')).toHaveCount(0);
  const measured = await page.evaluate(() => {
    const root = document.querySelector<HTMLElement>('.m-layout');
    const panorama = root?.querySelector<HTMLElement>('.spectrum-split-region');
    if (!root || !panorama) throw new Error('portrait scope surfaces not found');
    // The FAB mounts outside the .m-layout scroll root — query it directly.
    const ptt = document.querySelector<HTMLElement>('.ptt-fab-label');
    return {
      panoramaHeight: panorama.getBoundingClientRect().height,
      docScrollWidth: document.documentElement.scrollWidth,
      innerWidth,
      pttFont: ptt ? parseFloat(getComputedStyle(ptt).fontSize) : null,
    };
  });
  writeFileSync(info.outputPath('mor-2851-panorama.json'), JSON.stringify(measured, null, 2));
  await info.attach('panorama', { body: JSON.stringify(measured), contentType: 'application/json' });
  // The panorama keeps its box: at least 190 CSS px of spectrum + waterfall.
  expect(measured.panoramaHeight).toBeGreaterThanOrEqual(190);
  // No page-level horizontal overflow.
  expect(measured.docScrollWidth).toBeLessThanOrEqual(measured.innerWidth);
  // The FAB's PTT label carries the 16px floor too.
  expect(measured.pttFont).not.toBeNull();
  expect(measured.pttFont!).toBeGreaterThanOrEqual(16);
  expect(writes).toEqual([]);
});

// Core replays these same replies in
// tests/test_band_plan_response_goldens.py::test_committed_goldens_match_the_real_handlers.
test('panorama and its landscape and station overlays render without blur (MOR-2551)', async ({ page }) => {
  const readEffects = (selector: string) => page.locator(selector).evaluateAll((elements) => elements.map((element) => {
    const style = getComputedStyle(element);
    return {
      element: `${element.tagName}.${element.getAttribute('class') ?? ''}`,
      backdrop: style.getPropertyValue('backdrop-filter'),
      webkitBackdrop: style.getPropertyValue('-webkit-backdrop-filter'),
      filter: style.filter,
    };
  }));
  const writes = await prepare(page, scopeReadState);
  await page.route('**/api/v1/band-plan/layers', (route) => route.fulfill({ json: bandPlanGoldens.layers }));
  await page.route('**/api/v1/band-plan/config', (route) => route.fulfill({ json: bandPlanGoldens.config.US }));
  await page.setViewportSize({ width: 812, height: 375 });
  await page.goto('/');
  await settled(page);
  const overlay = page.locator('.m-ls-overlay');
  await expect(overlay).toBeVisible();
  await expect(overlay).toHaveCSS('position', 'absolute');
  // MOR-6056: the pin for the opaque black strip moved from the overlay
  // column to the bar row — the column itself now paints nothing, so the
  // not-yet-visible restoring line shows no band over the scope. Opaque in
  // every theme (github-light here): the bar has no blur any more, and its
  // text is hard-coded for a dark bar.
  await expect(page.locator('.m-ls-bar')).toHaveCSS('background-color', 'rgb(0, 0, 0)');
  await expect(page.locator('.spectrum-panel')).toBeVisible();
  const effects = await readEffects('.spectrum-panel, .spectrum-panel *, .m-ls-overlay, .m-ls-bar');
  await page.evaluate(async () => {
    if (document.fullscreenElement) await document.exitFullscreen();
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await settled(page);
  await expect(page.locator('.radio-layout')).toBeVisible();
  const toolbar = page.locator('.spectrum-toolbar.hosted');
  await expect(toolbar).toBeVisible();
  await toolbar.getByTestId('scope-more').click();
  const more = toolbar.getByTestId('scope-more-panel');
  await expect(more).toBeVisible();
  const bands = more.getByTestId('scope-more-section-bands');
  await bands.locator('summary').click();
  await expect(bands.getByTestId('scope-more-layers')).toBeVisible();
  const stations = bands.getByRole('button', { name: 'Shortwave broadcast schedule', exact: true });
  await expect(stations).toBeVisible();
  await expect(stations).toBeEnabled();
  await stations.click();
  await expect(more).toHaveCount(0);
  await expect(page.locator('.eibi-modal')).toBeVisible();
  const backdrop = page.locator('.eibi-backdrop');
  await expect(backdrop).toBeVisible();
  await expect(backdrop).toHaveCSS('position', 'fixed');
  await expect(backdrop).toHaveCSS('background-color', 'rgba(0, 0, 0, 0.5)');
  effects.push(...await readEffects('.spectrum-panel, .spectrum-panel *, .eibi-backdrop, .eibi-backdrop *'));
  expect(effects.length).toBeGreaterThan(3);
  for (const effect of effects) {
    expect(effect.backdrop, effect.element).toBe('none');
    expect(['', 'none'], effect.element).toContain(effect.webkitBackdrop);
    expect(effect.filter, effect.element).not.toMatch(/\bblur\s*\(/);
  }
  expect(writes).toEqual([]);
});

// Landscape is MEASURED only (owner ruling: portrait-only change) — the
// numbers are reported, nothing is asserted and nothing is changed there.
test('landscape button label sizes measured, report only (MOR-2816)', async ({ page }, info) => {
  await prepare(page);
  await page.setViewportSize({ width: 812, height: 375 });
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-landscape')).toBeVisible();
  const buttons = await page.evaluate(auditScript);
  const measured = {
    count: buttons.length,
    histogram: fontHistogram(buttons),
    heights: buttons.reduce<Record<string, number>>((acc, b) => {
      acc[b.height] = (acc[b.height] ?? 0) + 1;
      return acc;
    }, {}),
  };
  console.log(`MOR-2816 landscape measured: ${JSON.stringify(measured)}`);
  await info.attach('landscape-measured', {
    body: JSON.stringify({ measured, buttons }, null, 2), contentType: 'application/json',
  });
  expect(measured.count).toBeGreaterThan(0);
});

for (const [width, height] of [[390, 844], [430, 932]]) {
  test(`portrait shows no deck; landscape unkey stays reachable at ${width}x${height}`, async ({ page }, info) => {
    const writes = await prepare(page);
    await page.setViewportSize({ width, height });
    await page.goto('/');
    await settled(page);
    await checkPortraitMinimal(page);
    await page.setViewportSize({ width: height, height: width });
    await expect(page.locator('.m-landscape')).toBeVisible();
    await checkLandscapeUnkey(page, info, 'landscape');
    await page.evaluate(async () => {
      if (document.fullscreenElement) await document.exitFullscreen();
    });
    await page.setViewportSize({ width, height });
    await expect(page.locator('.m-layout')).toBeVisible();
    await checkPortraitMinimal(page);
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: 44, bottom: 34 } });
    await expect(page.locator('.m-tuning-strip')).toHaveCSS('padding-bottom', '34px');
    // MOR-2874: the strip grew from 52px to 76px to host the PTT FAB
    // (72px + 2px clearance) as a fixed sibling outside the scroller.
    await expect(page.locator('.m-tuning-strip')).toHaveCSS('height', '110px');
    expect(writes).toEqual([]);
  });
}

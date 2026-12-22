/**
 * MOR-6056 — the phone's three status lines (radio-link loss, RX-audio
 * restore failed, RX audio restoring) must never move the controls.
 *
 * The lines share one placement per orientation, drawn over the panorama
 * and taking no layout space: in landscape the line lives in the
 * absolutely positioned `.m-ls-overlay` column directly under the bar row;
 * in portrait it lives in the zero-height `.m-line-overlay` host over the
 * top of `.m-content`. Only one line shows at a time — the link-loss line
 * wins over the audio lines. The restoring line appears only after it has
 * been wanted for 1 s (a CSS delayed appearance).
 *
 * The backend is stubbed like mobile-tx-warning-clearance.spec.ts: HTTP
 * routes serve the fixture documents, the control WebSocket acks commands
 * and heartbeat, and the lines are driven the way the server drives them —
 * the `audio_session` event (`state: 'recovering'`) for the restoring line
 * and `audioReceive.failure` (`code: 'core_rx_restore_failed'`) in the
 * state for the failure line; the connection-loss line comes from
 * `mockDisconnectedState`. The mock refuses `audio_retry` as
 * `not_applicable`, so the refusal text — which may wrap to several lines —
 * is part of one measured state.
 *
 * The restoring line's 1 s delay is checked without a clock race: the test
 * pauses the line's `restoring-appear` CSS animation and samples the
 * visibility just below and at 1000 ms. While the line is hidden a hit test
 * at its centre finds the scope below it — the landscape overlay column
 * paints nothing and catches nothing there (the black strip and the taps
 * belong to the bar row), and the portrait host catches nothing either.
 * Under the link-loss veil the landscape bar veils with the face and only
 * the connection-loss line keeps its colour.
 *
 * MOR-6056 web part: in landscape the scope's own message (the
 * `.scope-disconnected-overlay` family — "Scope disconnected —
 * reconnecting…" here) sits in the lower part of its area, always below
 * the place of a one-line status line. For each of the three lines the
 * test measures the message's own content box against the line's box (no
 * overlap) and checks the message is fully inside the viewport with a hit
 * test at its centre, plus one state whose message carries a button (the
 * radio keeping its panorama off) while the failure line stands.
 */

import { expect, test, type Locator, type Page } from '@playwright/test';
import {
  fulfillControllerRoute,
  mockCapabilities,
  mockControllerHeartbeatAck,
  mockDisconnectedState,
  mockInfo,
  mockLocalControllerStatus,
  mockState,
} from './fixtures';
import type { ServerState } from '../../../src/lib/types/state';

const workspace = {
  version: 1,
  layout: 'standard',
  designLanguage: 'studioline',
  theme: 'github-light',
};

const RX_RESTORE_FAILED = {
  schemaVersion: 1,
  failure: {
    stage: 'rx_recovery',
    code: 'core_rx_restore_failed',
    reason: 'retries_exhausted',
  },
} as const;

const failureState: ServerState = { ...mockState, audioReceive: RX_RESTORE_FAILED };
const disconnectedWithFailureState: ServerState = {
  ...mockDisconnectedState,
  audioReceive: RX_RESTORE_FAILED,
};

// The radio keeps its panorama off (MOR-5640: the scope-hidden overlay with
// the operator's turn-on button) while the RX-audio failure line stands.
const hiddenScopeWithFailureState: ServerState = {
  ...failureState,
  radioHealth: {
    serverReachable: true,
    radioLink: 'connected',
    readiness: 'ready',
    likelyCause: 'unknown',
    sinceMs: 0,
    lastError: null,
    scopeHidden: true,
    scopeHiddenCause: 'scope_paused',
  },
};

const managedRx = {
  schemaVersion: 1,
  sampledAt: '2026-12-22T00:00:00.000Z',
  managedTransmit: {
    status: 'available',
    intent: { kind: 'rx' },
    releaseRequired: false,
    lastError: null,
    lastActuation: null,
    abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
  },
  txObservation: { observedPtt: 'off' },
};

// A release still owed (`txClaim` → 'owed'): the portrait tuning strip
// shows UNKEY in the FAB's place instead of PTT.
const managedOwed = {
  ...managedRx,
  managedTransmit: { ...managedRx.managedTransmit, releaseRequired: true },
};

const RECOVERING_EVENT = { type: 'event', name: 'audio_session', data: { state: 'recovering' } };
const LIVE_EVENT = { type: 'event', name: 'audio_session', data: { state: 'rx_only' } };

interface Box {
  x: number;
  y: number;
  width: number;
  height: number;
}

interface Prepared {
  setState: (next: ServerState) => void;
  setManaged: (next: unknown) => void;
  sendControl: (frame: unknown) => void;
  commands: string[];
}

test.use({ hasTouch: true, isMobile: true });

async function prepare(page: Page): Promise<Prepared> {
  let servedState: ServerState = mockState;
  let managedDoc: unknown = managedRx;
  const commands: string[] = [];
  let control: { send: (msg: string) => void } | null = null;

  await page.addInitScript((value) => {
    localStorage.setItem('rigplane:workspace', JSON.stringify(value));
    localStorage.setItem('rigplane.i18n.locale', 'en-US');
  }, workspace);

  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (request.method() !== 'GET') {
      // Controller session admission (MOR-3534: one local session per
      // browser, docs/api/web.md) is transport, not a radio write.
      if (pathname === '/api/v1/controller') return fulfillControllerRoute(route);
      await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' });
      return;
    }
    const body = pathname === '/api/v1/state' ? servedState
      : pathname === '/api/v1/capabilities' ? mockCapabilities
      : pathname === '/api/v1/managed-transmit' ? managedDoc
      : pathname === '/api/v1/info' ? mockInfo
      : pathname === '/api/v1/controller' ? mockLocalControllerStatus
      : {};
    await route.fulfill({
      status: pathname.startsWith('/api/local/') ? 404 : 200,
      contentType: 'application/json',
      body: JSON.stringify(body),
    });
  });

  await page.routeWebSocket(/.*/, (socket) => {
    const pathname = new URL(socket.url()).pathname;
    socket.onMessage((message) => {
      if (pathname !== '/api/v1/ws' || typeof message !== 'string') return;
      const frame = JSON.parse(message) as { id?: string; name?: string; type?: string };
      // Real Core acks session heartbeats (`controller_authority.py:
      // heartbeat`); they are keepalive, not a radio command.
      if (frame.type === 'controller_heartbeat') {
        socket.send(JSON.stringify(mockControllerHeartbeatAck));
        return;
      }
      if ((frame.type !== 'cmd' && frame.type !== 'command') || !frame.id || !frame.name) return;
      commands.push(frame.name);
      const result = frame.name === 'audio_retry' ? { accepted: false, reason: 'not_applicable' } : undefined;
      setTimeout(() => socket.send(JSON.stringify({
        type: 'response', id: frame.id, ok: true, ...(result ? { result } : {}),
      })), 0);
    });
    if (pathname === '/api/v1/ws') {
      control = socket;
      socket.send(JSON.stringify({
        type: 'state_update',
        data: { ...servedState, type: 'full', data: servedState },
      }));
    }
  });

  return {
    setState: (next) => { servedState = next; },
    setManaged: (next) => { managedDoc = next; },
    sendControl: (frame) => control?.send(JSON.stringify(frame)),
    commands,
  };
}

async function settled(page: Page): Promise<void> {
  await expect(page.locator('.m-layout, .m-landscape')).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
}

/** Records the boxes of the given keys; keys absent in the DOM are skipped. */
async function measureKeys(page: Page, selectors: Record<string, string>): Promise<Record<string, Box>> {
  const boxes: Record<string, Box> = {};
  for (const [name, selector] of Object.entries(selectors)) {
    const locator = page.locator(selector).first();
    if ((await locator.count()) > 0 && (await locator.isVisible())) {
      const box = await locator.boundingBox();
      if (box) boxes[name] = box;
    }
  }
  return boxes;
}

/** Every key the baseline recorded must still be there with the identical box. */
function expectBoxesUnmoved(
  baseline: Record<string, Box>,
  actual: Record<string, Box>,
  label: string,
): void {
  for (const [name, box] of Object.entries(baseline)) {
    expect(actual[name], `${label}: key "${name}" missing or moved`).toEqual(box);
  }
}

interface ScopeMessageProbe {
  box: Box;
  viewport: { width: number; height: number };
  hitIsLine: boolean;
  hitInMessage: boolean;
  hitInScope: boolean;
}

/**
 * MOR-6056 web part: probes the scope's own message against the status
 * line showing in landscape. The overlay host is `inset: 0` and
 * pointer-inert by design, so the probe measures the message's own content
 * box (a Range over the host's children) and hit-tests its centre: the hit
 * must never land on the status line; it lands on the message's button
 * when there is one, otherwise on the scope surface directly under the
 * pointer-inert text.
 */
async function probeScopeMessage(page: Page, lineTestId: string): Promise<ScopeMessageProbe> {
  const overlay = page.locator('.spectrum-area .scope-disconnected-overlay').first();
  await expect(overlay, `scope message missing while ${lineTestId} stands`).toBeVisible();
  return overlay.evaluate((el, lineSel): ScopeMessageProbe => {
    const range = document.createRange();
    range.selectNodeContents(el);
    const r = range.getBoundingClientRect();
    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return {
      box: { x: r.x, y: r.y, width: r.width, height: r.height },
      viewport: { width: innerWidth, height: innerHeight },
      hitIsLine: hit !== null && hit.closest(lineSel) !== null,
      hitInMessage: hit !== null && (hit === el || el.contains(hit)),
      hitInScope: hit !== null && hit.closest('.spectrum-area') !== null,
    };
  }, `[data-testid="${lineTestId}"]`);
}

/** The message box clears the line box and stays fully inside the viewport. */
async function expectScopeMessageClear(
  page: Page,
  line: Locator,
  lineTestId: string,
  label: string,
): Promise<void> {
  const probe = await probeScopeMessage(page, lineTestId);
  const lineBox = (await line.boundingBox())!;
  expect(probe.box.y, `${label}: the scope message is under the status line`)
    .toBeGreaterThanOrEqual(lineBox.y + lineBox.height - 0.5);
  expect(probe.box.y, `${label}: the scope message starts above the viewport`)
    .toBeGreaterThanOrEqual(0);
  expect(probe.box.x, `${label}: the scope message starts left of the viewport`)
    .toBeGreaterThanOrEqual(0);
  expect(probe.box.y + probe.box.height, `${label}: the scope message runs past the viewport bottom`)
    .toBeLessThanOrEqual(probe.viewport.height + 0.5);
  expect(probe.box.x + probe.box.width, `${label}: the scope message runs past the viewport right edge`)
    .toBeLessThanOrEqual(probe.viewport.width + 0.5);
  expect(probe.hitIsLine, `${label}: the status line covers the scope message`).toBe(false);
  expect(probe.hitInMessage || probe.hitInScope,
    `${label}: hit test at the scope message centre finds neither message nor scope`).toBe(true);
}

interface DelayProbeResult {
  animationFound: boolean;
  hiddenVisibility: string | null;
  visibleVisibility: string | null;
  hitIsLine: boolean | null;
  hitScopeClass: string | null;
  hostPointerEvents: string | null;
  hostBackground: string | null;
  barPointerEvents: string | null;
  barBackground: string | null;
}

/**
 * Checks the restoring line's 1 s delayed appearance without a clock race:
 * pauses the line's `restoring-appear` CSS animation, samples the visibility
 * and the hit test just below the 1000 ms delay and the visibility at it,
 * then hands the animation back to the live clock.
 */
async function probeRestoringDelay(
  restoring: Locator,
  selectors: { host: string; hitScope: string; bar?: string },
): Promise<DelayProbeResult> {
  return restoring.evaluate((line, sel): DelayProbeResult => {
    const empty: DelayProbeResult = {
      animationFound: false,
      hiddenVisibility: null,
      visibleVisibility: null,
      hitIsLine: null,
      hitScopeClass: null,
      hostPointerEvents: null,
      hostBackground: null,
      barPointerEvents: null,
      barBackground: null,
    };
    // Svelte prefixes scoped keyframes (`svelte-<hash>-restoring-appear`),
    // so match the end of the name, not the whole of it.
    const animation = line.getAnimations().find(
      (candidate) => (candidate as CSSAnimation).animationName.endsWith('restoring-appear'),
    );
    if (!animation) return empty;
    const read = (selector: string | undefined, prop: 'backgroundColor' | 'pointerEvents') => {
      const element = selector ? document.querySelector(selector) : null;
      return element ? getComputedStyle(element)[prop] : null;
    };
    animation.pause();
    animation.currentTime = 999;
    const box = line.getBoundingClientRect();
    const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
    const result: DelayProbeResult = {
      ...empty,
      animationFound: true,
      hiddenVisibility: getComputedStyle(line).visibility,
      hitIsLine: hit !== null && (hit === line || line.contains(hit)),
      hitScopeClass: hit?.closest(sel.hitScope)?.className ?? null,
      hostPointerEvents: read(sel.host, 'pointerEvents'),
      hostBackground: read(sel.host, 'backgroundColor'),
      barPointerEvents: read(sel.bar, 'pointerEvents'),
      barBackground: read(sel.bar, 'backgroundColor'),
    };
    animation.currentTime = 1000;
    result.visibleVisibility = getComputedStyle(line).visibility;
    // Rewind instead of clearing: currentTime may not go from resolved back
    // to unresolved, so hand the animation back to the clock via play().
    animation.currentTime = 0;
    animation.play();
    return result;
  }, selectors);
}

const PORTRAIT_KEYS = {
  ptt: '.ptt-fab',
  tuneDownFast: '.m-tuning-strip .m-tune-btn >> nth=0',
  tuneDown: '.m-tuning-strip .m-tune-btn >> nth=1',
  tuneStep: '.m-tune-step',
  settings: '.m-settings-btn',
  chipFirst: '.m-chip >> nth=0',
};

const LANDSCAPE_KEYS = {
  unkey: '.m-ls-unkey',
  ptt: '.m-ls-ptt',
  modeFirst: '.m-ls-mode-btn >> nth=0',
  modeSecond: '.m-ls-mode-btn >> nth=1',
  step: '.m-ls-step-btn',
  tuneDown: '.m-ls-controls .m-ls-tune-btn >> nth=0',
};

test('portrait: the status lines never move the keys', async ({ page }) => {
  const prepared = await prepare(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-layout')).toBeVisible();

  // Baseline: no line shown.
  await expect(page.getByTestId('radio-link-line')).toHaveCount(0);
  await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
  await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);
  const baseline = await measureKeys(page, PORTRAIT_KEYS);
  expect(Object.keys(baseline).length, 'portrait: not enough keys measured').toBeGreaterThanOrEqual(5);

  // Restoring: the line is driven by the audio_session event and becomes
  // visible only after its 1 s delayed appearance; nothing moves. The delay
  // is sampled on the paused CSS animation, not against the wall clock.
  prepared.sendControl(RECOVERING_EVENT);
  const restoring = page.getByTestId('rx-audio-restoring');
  await expect(restoring).toBeAttached();
  const probe = await probeRestoringDelay(restoring, { host: '.m-line-host', hitScope: '.m-content' });
  expect(probe.animationFound, 'portrait: restoring-appear animation not found').toBe(true);
  expect(probe.hiddenVisibility, 'portrait: restoring line visible before its 1 s delay').toBe('hidden');
  expect(probe.visibleVisibility, 'portrait: restoring line not visible at its 1 s delay').toBe('visible');
  // While the line is hidden it catches no tap: a hit test at its centre
  // finds the content below, and the host itself is tap-transparent.
  expect(probe.hitIsLine, 'portrait: the hidden line caught the tap').toBe(false);
  expect(probe.hitScopeClass, 'portrait: hit test under the hidden line missed the content').not.toBeNull();
  expect(probe.hostPointerEvents, 'portrait: the line host catches taps').toBe('none');
  await expect(restoring, 'restoring line never appeared').toBeVisible({ timeout: 5_000 });
  expectBoxesUnmoved(baseline, await measureKeys(page, PORTRAIT_KEYS), 'portrait/restoring');
  prepared.sendControl(LIVE_EVENT);
  await expect(restoring).toHaveCount(0);

  // Failure: audioReceive.failure in the state. Retry stays clickable and
  // its refusal text (which may wrap) moves nothing either.
  prepared.setState(failureState);
  await page.goto('/');
  await settled(page);
  const failure = page.getByTestId('rx-audio-restore-failed');
  await expect(failure).toBeVisible();
  expectBoxesUnmoved(baseline, await measureKeys(page, PORTRAIT_KEYS), 'portrait/failure');
  const retriesBefore = prepared.commands.filter((name) => name === 'audio_retry').length;
  await failure.getByRole('button').click();
  await expect.poll(() => prepared.commands.filter((name) => name === 'audio_retry').length)
    .toBe(retriesBefore + 1);
  await expect(failure.getByText(/Audio retry is not available/)).toBeVisible();
  expectBoxesUnmoved(baseline, await measureKeys(page, PORTRAIT_KEYS), 'portrait/failure-refusal');

  // Connection loss wins: with the failure retained in the state and a
  // restoring event on top, only the link-loss line shows.
  prepared.setState(disconnectedWithFailureState);
  await page.goto('/');
  await settled(page);
  await expect(page.getByTestId('radio-link-line')).toBeVisible();
  await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
  prepared.sendControl(RECOVERING_EVENT);
  await page.waitForTimeout(1_300);
  await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);
  await expect(page.getByTestId('radio-link-line')).toBeVisible();
  expectBoxesUnmoved(baseline, await measureKeys(page, PORTRAIT_KEYS), 'portrait/link-loss');

  // The owed-release variant: UNKEY sits in the FAB's place in the tuning
  // strip; the restoring line still moves nothing.
  prepared.setManaged(managedOwed);
  prepared.setState(mockState);
  await page.goto('/');
  await settled(page);
  const unkey = page.getByTestId('ptt-fab-unkey');
  await expect(unkey).toBeVisible();
  const owedKeys = {
    unkey: '[data-testid="ptt-fab-unkey"]',
    tuneStep: '.m-tune-step',
    tuneDown: '.m-tuning-strip .m-tune-btn >> nth=1',
  };
  const owedBaseline = await measureKeys(page, owedKeys);
  prepared.sendControl(RECOVERING_EVENT);
  await expect(page.getByTestId('rx-audio-restoring')).toBeVisible({ timeout: 5_000 });
  expectBoxesUnmoved(owedBaseline, await measureKeys(page, owedKeys), 'portrait/owed-restoring');
});

test('landscape: the status lines never move the bar or its keys', async ({ page }) => {
  const prepared = await prepare(page);
  await page.setViewportSize({ width: 844, height: 390 });
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-landscape')).toBeVisible();

  await expect(page.getByTestId('radio-link-line')).toHaveCount(0);
  await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
  const baseline = await measureKeys(page, LANDSCAPE_KEYS);
  expect(Object.keys(baseline).length, 'landscape: not enough keys measured').toBeGreaterThanOrEqual(6);
  const barBox = async () => (await page.locator('.m-ls-bar').boundingBox())!;

  // Restoring: attached right after the event, visible only after the 1 s
  // delayed appearance; the bar and its keys never move and the line sits
  // directly under the bar, never on top of a key. The delay is sampled on
  // the paused CSS animation, not against the wall clock.
  prepared.sendControl(RECOVERING_EVENT);
  const restoring = page.getByTestId('rx-audio-restoring');
  await expect(restoring).toBeAttached();
  const probe = await probeRestoringDelay(restoring, {
    host: '.m-ls-overlay',
    hitScope: '.m-ls-spectrum',
    bar: '.m-ls-bar',
  });
  expect(probe.animationFound, 'landscape: restoring-appear animation not found').toBe(true);
  expect(probe.hiddenVisibility, 'landscape: restoring line visible before its 1 s delay').toBe('hidden');
  expect(probe.visibleVisibility, 'landscape: restoring line not visible at its 1 s delay').toBe('visible');
  // While the line is hidden the overlay column paints no band and catches
  // no tap there: a hit test at the line's centre finds the scope below;
  // the black strip and the taps belong to the bar row.
  expect(probe.hitIsLine, 'landscape: the hidden line caught the tap').toBe(false);
  expect(probe.hitScopeClass, 'landscape: hit test under the hidden line missed the scope').not.toBeNull();
  expect(probe.hostBackground, 'landscape: the overlay column paints a band').toBe('rgba(0, 0, 0, 0)');
  expect(probe.hostPointerEvents, 'landscape: the overlay column catches taps').toBe('none');
  expect(probe.barBackground, 'landscape: the bar lost its black strip').toBe('rgb(0, 0, 0)');
  expect(probe.barPointerEvents, 'landscape: the bar no longer takes taps').toBe('auto');
  await expect(restoring, 'restoring line never appeared').toBeVisible({ timeout: 5_000 });
  expectBoxesUnmoved(baseline, await measureKeys(page, LANDSCAPE_KEYS), 'landscape/restoring');
  const restoringBox = (await restoring.boundingBox())!;
  const bar = await barBox();
  expect(restoringBox.y, 'landscape: restoring line overlaps the bar')
    .toBeGreaterThanOrEqual(bar.y + bar.height - 0.5);
  await expectScopeMessageClear(page, restoring, 'rx-audio-restoring', 'landscape/restoring');
  prepared.sendControl(LIVE_EVENT);
  await expect(restoring).toHaveCount(0);

  // Failure with Retry and its wrapping refusal text.
  prepared.setState(failureState);
  await page.goto('/');
  await settled(page);
  const failure = page.getByTestId('rx-audio-restore-failed');
  await expect(failure).toBeVisible();
  expectBoxesUnmoved(baseline, await measureKeys(page, LANDSCAPE_KEYS), 'landscape/failure');
  const failureBox = (await failure.boundingBox())!;
  expect(failureBox.y, 'landscape: failure line overlaps the bar')
    .toBeGreaterThanOrEqual((await barBox()).y + (await barBox()).height - 0.5);
  await expectScopeMessageClear(page, failure, 'rx-audio-restore-failed', 'landscape/failure');
  const retriesBefore = prepared.commands.filter((name) => name === 'audio_retry').length;
  await failure.getByRole('button').click();
  await expect.poll(() => prepared.commands.filter((name) => name === 'audio_retry').length)
    .toBe(retriesBefore + 1);
  await expect(failure.getByText(/Audio retry is not available/)).toBeVisible();
  expectBoxesUnmoved(baseline, await measureKeys(page, LANDSCAPE_KEYS), 'landscape/failure-refusal');
  await expectScopeMessageClear(page, failure, 'rx-audio-restore-failed', 'landscape/failure-refusal');

  // Connection loss wins over both audio lines.
  prepared.setState(disconnectedWithFailureState);
  await page.goto('/');
  await settled(page);
  const linkLine = page.getByTestId('radio-link-line');
  await expect(linkLine).toBeVisible();
  await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
  prepared.sendControl(RECOVERING_EVENT);
  await page.waitForTimeout(1_300);
  await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);
  await expect(linkLine).toBeVisible();
  const linkBox = (await linkLine.boundingBox())!;
  expect(linkBox.y, 'landscape: link line overlaps the bar')
    .toBeGreaterThanOrEqual((await barBox()).y + (await barBox()).height - 0.5);
  expectBoxesUnmoved(baseline, await measureKeys(page, LANDSCAPE_KEYS), 'landscape/link-loss');
  await expectScopeMessageClear(page, linkLine, 'radio-link-line', 'landscape/link-loss');

  // Under the link-loss veil the stale bar veils with the face; only the
  // connection-loss line keeps its colour. The veil trips on the 5 s
  // staleness threshold (connection.svelte.ts: STALE_THRESHOLD_MS) and the
  // mock sends no further state, so this is a wait for a certain event, not
  // a clock race.
  await expect(page.locator('.m-landscape'))
    .toHaveAttribute('data-link-fault', 'radio-silent', { timeout: 10_000 });
  const veil = await page.evaluate(() => {
    const readFilter = (selector: string) => {
      const element = document.querySelector(selector);
      return element ? getComputedStyle(element).filter : null;
    };
    return { bar: readFilter('.m-ls-bar'), line: readFilter('[data-testid="radio-link-line"]') };
  });
  expect(veil.bar, 'landscape: the stale bar kept full colour')
    .toBe('saturate(0.08) contrast(0.5) brightness(0.62)');
  expect(veil.line, 'landscape: the connection-loss line is veiled').toBe('none');

  // A message with a button — the radio keeps its panorama off (MOR-5640):
  // it must not disappear for as long as the failure line stands, and its
  // button stays hittable below the line.
  prepared.setState(hiddenScopeWithFailureState);
  await page.goto('/');
  await settled(page);
  const failureStanding = page.getByTestId('rx-audio-restore-failed');
  await expect(failureStanding).toBeVisible();
  const hidden = page.getByTestId('scope-hidden-overlay');
  await expect(hidden).toBeVisible();
  await expectScopeMessageClear(page, failureStanding, 'rx-audio-restore-failed',
    'landscape/button-message');
  const turnOnProbe = await page.getByTestId('scope-turn-on').evaluate((el, lineSel) => {
    const r = el.getBoundingClientRect();
    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return {
      box: { x: r.x, y: r.y, width: r.width, height: r.height },
      hitIsButton: hit === el,
      hitIsLine: hit !== null && hit.closest(lineSel) !== null,
    };
  }, '[data-testid="rx-audio-restore-failed"]');
  const standingBox = (await failureStanding.boundingBox())!;
  expect(turnOnProbe.box.y, 'landscape/button-message: the button is under the status line')
    .toBeGreaterThanOrEqual(standingBox.y + standingBox.height - 0.5);
  expect(turnOnProbe.hitIsLine, 'landscape/button-message: the status line covers the button')
    .toBe(false);
  expect(turnOnProbe.hitIsButton, 'landscape/button-message: the button is not hittable').toBe(true);
});

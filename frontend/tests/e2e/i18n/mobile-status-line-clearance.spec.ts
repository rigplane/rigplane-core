/**
 * MOR-6056 — the phone's three status lines (radio-link loss, RX-audio
 * restore failed, RX audio restoring) must never move the controls.
 *
 * The lines share one placement per orientation, drawn over the panorama
 * and taking no layout space: in landscape the line lives in the
 * absolutely positioned `.m-ls-overlay` column directly under the bar row;
 * in portrait it lives in the zero-height sticky `.m-line-overlay` host
 * right after the panorama block — the line rides the panorama's LOWER
 * edge over the waterfall (directly above the TX fault line and the chip
 * row) and, once the panorama has scrolled away, sticks to the top edge
 * of the scroll area while the keys scroll out from under it. Only one
 * line shows at a time — the link-loss line wins over the audio lines.
 * The restoring line appears only after it has been wanted for 1 s (a CSS
 * delayed appearance).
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
 *
 * The refusal sweep at the end takes the failure line after a refused
 * Retry through every refusal text in en-US, ru-RU and ja-JP, portrait
 * 390x844 and 360x740, landscape 844x390 and 667x375: no control covered,
 * Retry reachable, and in portrait every line (restoring, link-loss, and
 * the failure line both in its message state and with every refusal text)
 * capped at 80 px of real content.
 * One real Retry per case; the other texts are measured in place on the
 * refusal span. The last two tests pin Retry's place: in portrait its
 * right edge never moves between the message, the pending wait, the
 * refusal and the return after the refusal's 5 s self-dismiss, with the
 * focus held on the button throughout; in landscape Retry stands right
 * of the text in the message and the refusal state alike.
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
import type { Capabilities } from '../../../src/lib/types/capabilities';
import type { ServerState } from '../../../src/lib/types/state';
import enUS from '../../../src/lib/i18n/locales/en-US.json' with { type: 'json' };
import jaJP from '../../../src/lib/i18n/locales/ja-JP.json' with { type: 'json' };
import ruRU from '../../../src/lib/i18n/locales/ru-RU.json' with { type: 'json' };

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
const hiddenScopeHealth: NonNullable<ServerState['radioHealth']> = {
  serverReachable: true,
  radioLink: 'connected',
  readiness: 'ready',
  likelyCause: 'unknown',
  sinceMs: 0,
  lastError: null,
  scopeHidden: true,
  scopeHiddenCause: 'scope_paused',
};

const hiddenScopeWithFailureState: ServerState = {
  ...failureState,
  radioHealth: hiddenScopeHealth,
};

// The same hidden panorama without the failure: the no-line baseline for
// the button-message state, so the scope message's own button is collected
// and hit-tested like every other control.
const hiddenScopeState: ServerState = {
  ...mockState,
  radioHealth: hiddenScopeHealth,
};

// MOR-6056 web part: the button-message panorama state under a lost link —
// the link-loss line wins over the audio lines while the radio keeps its
// panorama off. Whichever panorama message the panel then shows (the
// hidden message with its Resume, or the disconnected message) must stay
// clear of the line.
const disconnectedHiddenScopeState: ServerState = {
  ...disconnectedWithFailureState,
  radioHealth: {
    ...mockDisconnectedState.radioHealth!,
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
// keeps PTT and offers UNKEY beside it in the strip
// (`ptt-strip-unkey`). While the radio itself REPORTS transmit
// (`txClaim` → 'owed-on-air', `managedOwedOnAir` below) UNKEY takes the
// FAB's place instead (`ptt-fab-unkey`). MOR-6189.
const managedOwed = {
  ...managedRx,
  managedTransmit: { ...managedRx.managedTransmit, releaseRequired: true },
};

// The same owed release with the readback still saying TX: the radio
// reports keyed, so UNKEY takes the FAB's own place and no idle PTT shows
// while the release is still owed.
const managedOwedOnAir = {
  ...managedRx,
  managedTransmit: { ...managedRx.managedTransmit, releaseRequired: true },
  txObservation: { observedPtt: 'on' },
};

// The two owed-release states (MOR-6189) every portrait owed section
// covers: 'owed-on-air' (UNKEY in the FAB's place, no idle PTT) and
// 'owed' (UNKEY in the strip beside a kept PTT).
const owedVariants = [
  {
    name: 'owed-on-air',
    managed: managedOwedOnAir,
    unkey: '[data-testid="ptt-fab-unkey"]',
    other: '[data-testid="ptt-strip-unkey"]',
  },
  {
    name: 'owed',
    managed: managedOwed,
    unkey: '[data-testid="ptt-strip-unkey"]',
    other: '[data-testid="ptt-fab-unkey"]',
  },
] as const;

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
  /** Sends on the control socket of the current page, once it has subscribed. */
  sendControl: (frame: unknown) => Promise<void>;
  commands: string[];
  /** Sends the audio_retry responses held back by { holdRetry: true }. */
  releaseRetries: () => void;
}

test.use({ hasTouch: true, isMobile: true });

async function prepare(
  page: Page,
  options: { locale?: string; holdRetry?: boolean; capabilities?: Capabilities; theme?: string } = {},
): Promise<Prepared> {
  let servedState: ServerState = mockState;
  let managedDoc: unknown = managedRx;
  const commands: string[] = [];
  // The control socket of the current document: forgotten on a navigation,
  // known again once the new page has subscribed. An event written to the
  // socket of the page before is lost (MOR-6380).
  let control: { send: (msg: string) => void } | null = null;
  page.on('request', (request) => {
    if (request.isNavigationRequest() && request.frame() === page.mainFrame()) control = null;
  });
  // With holdRetry the mock acks an audio_retry only when the test calls
  // releaseRetries() — the pending state (Retry disabled, response still
  // out) becomes a certain state instead of a clock race.
  const heldResponses: (() => void)[] = [];

  await page.addInitScript((value) => {
    localStorage.setItem('rigplane:workspace', JSON.stringify(value.workspace));
    localStorage.setItem('rigplane.i18n.locale', value.locale);
    // MOR-6056 web part: the trusted pointer events that reached the page,
    // by target — the proof that a press landed on the key it aimed at.
    const browser = window as Window & {
      __trustedPointerTargets?: Array<{ event: string; trusted: boolean; target: string }>;
    };
    browser.__trustedPointerTargets = [];
    for (const eventName of ['pointerdown', 'pointerup', 'click']) {
      document.addEventListener(eventName, (event) => {
        const target = event.target instanceof Element ? event.target : null;
        browser.__trustedPointerTargets?.push({
          event: event.type,
          trusted: event.isTrusted,
          target: target?.closest('button')?.getAttribute('data-testid')
            ?? target?.closest('[data-testid]')?.getAttribute('data-testid')
            ?? target?.tagName
            ?? 'unknown',
        });
      }, true);
    }
  }, {
    workspace: { ...workspace, theme: options.theme ?? workspace.theme },
    locale: options.locale ?? 'en-US',
  });

  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    // MOR-6352: UNKEY releases through the managed-transmit command
    // endpoint (`managed-transmit-client.ts`: `command('force_off')` → POST
    // `…/command`, 202 when accepted). Recorded in `commands` like the WS
    // command names so a test can count releases; no existing case posts
    // here (they all got 404 before), so nothing else changes.
    if (request.method() === 'POST' && pathname === '/api/v1/managed-transmit/command') {
      const body = request.postDataJSON() as { operation?: unknown };
      if (typeof body.operation === 'string') commands.push(body.operation);
      await route.fulfill({ status: 202, contentType: 'application/json', body: '{}' });
      return;
    }
    if (request.method() !== 'GET') {
      // Controller session admission (MOR-3534: one local session per
      // browser, docs/api/web.md) is transport, not a radio write.
      if (pathname === '/api/v1/controller') return fulfillControllerRoute(route);
      await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' });
      return;
    }
    const body = pathname === '/api/v1/state' ? servedState
      : pathname === '/api/v1/capabilities' ? options.capabilities ?? mockCapabilities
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
      if (frame.type === 'subscribe') {
        control = socket;
        return;
      }
      if (frame.type === 'controller_heartbeat') {
        socket.send(JSON.stringify(mockControllerHeartbeatAck));
        return;
      }
      if ((frame.type !== 'cmd' && frame.type !== 'command') || !frame.id || !frame.name) return;
      commands.push(frame.name);
      const result = frame.name === 'audio_retry' ? { accepted: false, reason: 'not_applicable' } : undefined;
      const respond = () => socket.send(JSON.stringify({
        type: 'response', id: frame.id, ok: true, ...(result ? { result } : {}),
      }));
      if (frame.name === 'audio_retry' && options.holdRetry) {
        heldResponses.push(respond);
        return;
      }
      setTimeout(respond, 0);
    });
    if (pathname === '/api/v1/ws') {
      socket.send(JSON.stringify({
        type: 'state_update',
        data: { ...servedState, type: 'full', data: servedState },
      }));
    }
  });

  return {
    setState: (next) => { servedState = next; },
    setManaged: (next) => { managedDoc = next; },
    sendControl: async (frame) => {
      await expect
        .poll(() => control !== null, { message: 'the current page has no subscribed control socket' })
        .toBe(true);
      control!.send(JSON.stringify(frame));
    },
    commands,
    releaseRetries: () => {
      for (const respond of heldResponses.splice(0)) respond();
    },
  };
}

async function settled(page: Page): Promise<void> {
  await expect(page.locator('.m-layout, .m-landscape')).toBeVisible();
  // MOR-6591: the page is drawn twice while it loads — without the radio's
  // capabilities, then with them: keys appear (the mode keys, the TX chip,
  // PTT), the panorama too, and everything else moves. Anything read from the
  // first drawing is of the wrong screen, or null for a node that just went.
  // Only the second drawing has these: the portrait TX chip (whichever chip is
  // open) and the landscape mode keys.
  const portrait = page.locator('.m-layout .m-chip[aria-controls="m-chip-panel-tx"]');
  const landscape = page.locator('.m-ls-bar button').filter({ hasText: /^\s*USB\s*$/ });
  await expect(portrait.or(landscape)).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
}

/* ── MOR-6056 web part, portrait placement ────────────────────────────
   The line rides the panorama's LOWER edge: at most 80 px tall, inside
   the bottom 80 px band of the panorama block (always waterfall —
   MIN_WATERFALL_HEIGHT in SpectrumPanel.svelte), its bottom flush with
   the block, never reaching up to the S-meter bar. */

/** The line sits in the bottom 80 px band of the panorama, flush with its lower edge, below the S-meter bar. */
async function expectLineAtLowerEdge(page: Page, line: Locator, label: string): Promise<void> {
  const lineBox = (await line.boundingBox())!;
  const spectrum = (await page.locator('.m-spectrum').boundingBox())!;
  const smeter = (await page.locator('.m-smeter-bar').boundingBox())!;
  expect(lineBox.height, `${label}: the line is taller than 80 px`).toBeLessThanOrEqual(80 + 0.5);
  expect(lineBox.y, `${label}: the line reaches above the waterfall's bottom 80 px band`)
    .toBeGreaterThanOrEqual(spectrum.y + spectrum.height - 80 - 0.5);
  expect(Math.abs(lineBox.y + lineBox.height - (spectrum.y + spectrum.height)),
    `${label}: the line is not flush with the panorama's lower edge`).toBeLessThanOrEqual(0.5);
  expect(lineBox.y, `${label}: the line reaches up to the S-meter bar`)
    .toBeGreaterThanOrEqual(smeter.y + smeter.height - 0.5);
}

/**
 * The scrolled case: the line sticks to the top edge of the scroll area
 * and every key in the scrolling content can be scrolled free of it —
 * centred, each is hit at its own centre, never on the line.
 *
 * MOR-6056 scroll-reach finding: at the reference phone heights the
 * stubbed chip panels are short — measured maxima under the panorama are
 * ~10 px at 390x844 and ~168 px at 360x740 (per chip), so there the
 * panorama can never scroll away and the pin never engages. The scrolled
 * case therefore runs with the window shortened to 500 px (a real
 * portrait geometry, no DOM manipulation): the same content then
 * genuinely scrolls past the pin threshold (260 − line height). The
 * reference viewport is restored afterwards.
 */
async function expectLineStickyAtTop(
  page: Page,
  viewport: { width: number; height: number },
  lineTestId: string,
  label: string,
): Promise<void> {
  const content = page.locator('.m-content');
  const line = page.getByTestId(lineTestId).first();
  await expect(line, `${label}: the line is not showing`).toBeVisible();
  await page.setViewportSize({ width: viewport.width, height: 500 });
  await settled(page);
  const scrolled = await content.evaluate((el) => {
    el.scrollTop = el.scrollHeight;
    return { scrollTop: el.scrollTop, max: el.scrollHeight - el.clientHeight };
  });
  const contentBox = (await content.boundingBox())!;
  const lineBox = (await line.boundingBox())!;
  // The pin engages once the panorama's lower edge has scrolled up to the
  // line's own height: 260 - H. Report both numbers in the failure text —
  // they are the answer to "how far can the panorama scroll away".
  expect(scrolled.scrollTop,
    `${label}: the panorama cannot scroll away far enough to pin the line`
      + ` (scrolled ${scrolled.scrollTop.toFixed(1)} of ${scrolled.max.toFixed(1)},`
      + ` need ${(260 - lineBox.height).toFixed(1)})`)
    .toBeGreaterThanOrEqual(260 - lineBox.height - 1);
  await expect(line, `${label}: the line is gone after scrolling`).toBeVisible();
  await expect.poll(async () => (await line.boundingBox())!.y,
    { message: `${label}: the line did not settle at the top edge of the scroll area`, timeout: 2_000 })
    .toBeCloseTo(contentBox.y, 0);
  const keys = page.locator('.m-content').getByRole('button');
  const count = await keys.count();
  expect(count, `${label}: suspiciously few keys in the scrolling content`).toBeGreaterThanOrEqual(5);
  for (let i = 0; i < count; i++) {
    const key = keys.nth(i);
    // The line's own controls (its Retry) are not "content keys".
    if (await key.evaluate((el, lineSel) => el.closest(lineSel) !== null, `[data-testid="${lineTestId}"]`)) {
      continue;
    }
    if (!(await key.isVisible())) continue;
    await key.evaluate((el) => el.scrollIntoView({ block: 'center' }));
    const probe = await key.evaluate((el, lineSel) => {
      const r = el.getBoundingClientRect();
      const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
      return {
        name: (el.textContent ?? '').trim().replace(/\s+/g, ' ').slice(0, 40),
        reachable: hit !== null && (hit === el || el.contains(hit)),
        hitIsLine: hit !== null && hit.closest(lineSel) !== null,
      };
    }, `[data-testid="${lineTestId}"]`);
    expect(probe.hitIsLine, `${label}: the line covers the key "${probe.name}"`).toBe(false);
    expect(probe.reachable, `${label}: the key "${probe.name}" is not hittable at its centre`).toBe(true);
  }
  await page.setViewportSize(viewport);
  await settled(page);
}

/**
 * Portrait variant of expectScopeMessageClear: the line rides the
 * panorama's lower edge, so the scope's own message (in the spectrum
 * graph pane) sits ABOVE it — the proof is no overlap, the message fully
 * inside the viewport, and a hit test at the message centre never landing
 * on the line.
 */
async function expectScopeMessageClearPortrait(
  page: Page,
  line: Locator,
  lineTestId: string,
  label: string,
): Promise<void> {
  const probe = await probeScopeMessage(page, lineTestId);
  const lineBox = (await line.boundingBox())!;
  expect(probe.box.y + probe.box.height, `${label}: the scope message is under the status line`)
    .toBeLessThanOrEqual(lineBox.y + 0.5);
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

/** The panorama's own Resume is hit at its centre, never on the line. */
async function expectTurnOnClear(page: Page, lineTestId: string, label: string): Promise<void> {
  const turnOn = page.getByTestId('scope-turn-on');
  await expect(turnOn, `${label}: the panorama's Resume button is missing`).toBeVisible();
  const probe = await turnOn.evaluate((el, lineSel) => {
    const r = el.getBoundingClientRect();
    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return {
      hitIsButton: hit !== null && (hit === el || el.contains(hit)),
      hitIsLine: hit !== null && hit.closest(lineSel) !== null,
    };
  }, `[data-testid="${lineTestId}"]`);
  expect(probe.hitIsLine, `${label}: the status line covers Resume`).toBe(false);
  expect(probe.hitIsButton, `${label}: Resume is not hittable at its centre`).toBe(true);
}

/** Drags the panorama's split separator to one end (waterfall min or max). */
async function dragDividerTo(page: Page, end: 'top' | 'bottom'): Promise<void> {
  const separator = page.locator('.spectrum-split-separator');
  const box = (await separator.boundingBox())!;
  const panelBox = (await page.locator('.m-spectrum .spectrum-panel').boundingBox())!;
  const x = box.x + box.width / 2;
  const targetY = end === 'bottom' ? panelBox.y + panelBox.height - 4 : panelBox.y + 4;
  await page.mouse.move(x, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(x, targetY, { steps: 8 });
  await page.mouse.up();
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
  // In the phone's landscape mount the messages come from the layer over
  // the spectrum row (`.scope-message-layer`), elsewhere from the area.
  const overlay = page.locator('.spectrum-area .scope-disconnected-overlay, .scope-message-layer .scope-disconnected-overlay').first();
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

/* ── MOR-6056 web part, the COVER proof ─────────────────────────────
   The two tests above prove the lines never MOVE the keys; the two
   below prove a line never COVERS a control or the frequency. The
   control list is collected from the live DOM — every visible button,
   role=button, link, select, slider and the panorama's resize
   separator, plus the frequency display — never a hand-written list,
   so a control added later joins the proof on its own. The status
   line's own Retry is excluded; the panorama's own controls (toolbar,
   resize handle, the "resume"-class buttons in scope messages) are
   collected like any other. */

const CONTROL_SELECTOR = [
  'button',
  '[role="button"]',
  'a[href]',
  'select',
  'input[type="range"]',
  '[role="slider"]',
  // The panorama's split handle is an interactive separator (tabbable,
  // aria-valuenow), not a plain separator — it counts as a control.
  '[role="separator"][tabindex]',
].join(', ');
const STATUS_LINE_SELECTOR =
  '[data-testid="radio-link-line"], [data-testid="rx-audio-restore-failed"], [data-testid="rx-audio-restoring"]';
const FREQUENCY_SELECTOR = '.m-vfo-freq .freq, .m-ls-vfo .freq';
const POINT_NAMES = ['centre', 'top-left', 'top-right', 'bottom-left', 'bottom-right'] as const;

interface CoverPoint {
  x: number;
  y: number;
  reachable: boolean;
  hitIsLine: boolean;
}

interface CoverProbe {
  name: string;
  kind: string;
  box: Box;
  /** Disabled / aria-disabled / pointer-events:none — intentionally inert. */
  inert: boolean;
  points: CoverPoint[];
}

/**
 * Collects every visible control on the page plus the frequency display
 * and hit-tests each at the centre and near the four corners. The DOM
 * order is stable while only a status line comes or goes (the line's own
 * buttons are excluded), so a probe matches its baseline by index.
 */
async function collectControls(page: Page): Promise<CoverProbe[]> {
  return page.evaluate(({ controlSelector, lineSelector, frequencySelector }) => {
    const lines = [...document.querySelectorAll(lineSelector)];
    const insideLine = (el: Element) => lines.some((line) => line.contains(el));
    const isVisible = (el: Element) => {
      const style = getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      const r = el.getBoundingClientRect();
      return r.width >= 2 && r.height >= 2
        && r.right > 0 && r.bottom > 0 && r.left < innerWidth && r.top < innerHeight;
    };
    const targets = [...document.querySelectorAll(controlSelector)]
      .filter((el) => !insideLine(el) && isVisible(el));
    const frequency = document.querySelector(frequencySelector);
    if (frequency && isVisible(frequency)) targets.push(frequency);
    return targets.map((el) => {
      const r = el.getBoundingClientRect();
      const inset = 3;
      const rawPoints = [
        { x: r.x + r.width / 2, y: r.y + r.height / 2 },
        { x: r.x + inset, y: r.y + inset },
        { x: r.x + r.width - inset, y: r.y + inset },
        { x: r.x + inset, y: r.y + r.height - inset },
        { x: r.x + r.width - inset, y: r.y + r.height - inset },
      ];
      const style = getComputedStyle(el);
      const textName = (el.textContent ?? '').trim().replace(/\s+/g, ' ').slice(0, 60);
      const name = el === frequency ? 'frequency display'
        : el.getAttribute('aria-label') ?? (textName !== '' ? textName : el.tagName.toLowerCase());
      return {
        name,
        kind: el === frequency ? 'frequency' : el.tagName.toLowerCase(),
        box: { x: r.x, y: r.y, width: r.width, height: r.height },
        inert: (el instanceof HTMLButtonElement || el instanceof HTMLSelectElement
            || el instanceof HTMLInputElement) && el.disabled
          || el.getAttribute('aria-disabled') === 'true'
          || style.pointerEvents === 'none',
        points: rawPoints.map((point) => {
          if (point.x < 0 || point.y < 0 || point.x >= innerWidth || point.y >= innerHeight) {
            return { ...point, reachable: false, hitIsLine: false };
          }
          const hit = document.elementFromPoint(point.x, point.y);
          return {
            ...point,
            reachable: hit !== null && (hit === el || el.contains(hit)),
            hitIsLine: hit !== null && lines.some((line) => hit === line || line.contains(hit)),
          };
        }),
      };
    });
  }, { controlSelector: CONTROL_SELECTOR, lineSelector: STATUS_LINE_SELECTOR, frequencySelector: FREQUENCY_SELECTOR });
}

function boxesOverlap(a: Box, b: Box): boolean {
  return a.x < b.x + b.width - 0.5 && b.x < a.x + a.width - 0.5
    && a.y < b.y + b.height - 0.5 && b.y < a.y + a.height - 0.5;
}

const fmtBox = (b: Box) => `x=${b.x.toFixed(1)} y=${b.y.toFixed(1)} w=${b.width.toFixed(1)} h=${b.height.toFixed(1)}`;

interface CoverSummary {
  total: number;
  reachable: number;
  boxOnly: string[];
}

/**
 * With `lineTestId` standing, every control a hit test found without the
 * line must still be found at the same points, and the line's box must
 * overlap no collected box. Under the connection-loss veil a control the
 * veil makes inert on purpose (disabled / pointer-events: none) is
 * compared by box only and its name is reported in `boxOnly`. Failure
 * messages carry the orientation and line (the label) and the control's
 * accessible name.
 */
async function expectNoControlCovered(
  page: Page,
  lineTestId: 'radio-link-line' | 'rx-audio-restore-failed' | 'rx-audio-restoring',
  baseline: CoverProbe[],
  label: string,
  options: { veil?: boolean } = {},
): Promise<CoverSummary> {
  const line = page.getByTestId(lineTestId).first();
  await expect(line, `${label}: the status line is not showing`).toBeVisible();
  const lineBox = (await line.boundingBox())!;
  const current = await collectControls(page);
  expect(current.length,
    `${label}: the control set changed with the line (baseline ${baseline.length}, now ${current.length})`)
    .toBe(baseline.length);
  const boxOnly: string[] = [];
  let reachable = 0;
  for (let i = 0; i < baseline.length; i++) {
    const before = baseline[i];
    const now = current[i];
    expect(now.name, `${label}: control #${i} changed from "${before.name}" to "${now.name}"`)
      .toBe(before.name);
    expect(boxesOverlap(lineBox, now.box),
      `${label}: the line's box overlaps "${now.name}"`
        + ` (line ${fmtBox(lineBox)}, "${now.name}" ${fmtBox(now.box)})`).toBe(false);
    const checkedPoints = before.points
      .map((point, j) => ({ ...point, j }))
      .filter((point) => point.reachable);
    if (checkedPoints.length === 0) continue;
    reachable++;
    let veiledInert = false;
    for (const point of checkedPoints) {
      const after = now.points[point.j];
      if (!after.reachable && options.veil && now.inert) {
        veiledInert = true;
        break;
      }
      const at = `${POINT_NAMES[point.j]} (${Math.round(point.x)},${Math.round(point.y)})`;
      expect(after.reachable,
        `${label}: "${now.name}" was reachable at ${at} without the line and is not with it`
          + (after.hitIsLine ? ' — the hit lands on the status line' : ''))
        .toBe(true);
      expect(after.hitIsLine, `${label}: the line covers "${now.name}" at ${at}`).toBe(false);
    }
    if (veiledInert) boxOnly.push(now.name);
  }
  // No console summary: the count proof stays as an assertion — every
  // state must hit-test-prove at least as many controls as the baseline
  // floor, so a degenerate probe (nothing reachable even without the
  // line) fails here instead of passing silently.
  expect(reachable, `${label}: too few controls were reachable without the line`)
    .toBeGreaterThanOrEqual(8);
  const summary: CoverSummary = { total: baseline.length, reachable, boxOnly };
  return summary;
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
  await prepared.sendControl(RECOVERING_EVENT);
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
  await prepared.sendControl(LIVE_EVENT);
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
  await expect(failure.getByText(/Retry is not available/)).toBeVisible();
  expectBoxesUnmoved(baseline, await measureKeys(page, PORTRAIT_KEYS), 'portrait/failure-refusal');

  // Connection loss wins: with the failure retained in the state and a
  // restoring event on top, only the link-loss line shows.
  prepared.setState(disconnectedWithFailureState);
  await page.goto('/');
  await settled(page);
  await expect(page.getByTestId('radio-link-line')).toBeVisible();
  await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
  await prepared.sendControl(RECOVERING_EVENT);
  await page.waitForTimeout(1_300);
  await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);
  await expect(page.getByTestId('radio-link-line')).toBeVisible();
  expectBoxesUnmoved(baseline, await measureKeys(page, PORTRAIT_KEYS), 'portrait/link-loss');
});

// The owed-release variants (MOR-6189): while the radio itself REPORTS
// transmit ('owed-on-air') UNKEY takes the FAB's place (`ptt-fab-unkey`,
// no idle PTT); a release that is only owed ('owed') keeps PTT with
// UNKEY beside it in the strip (`ptt-strip-unkey`). In each state the
// restoring line still moves nothing — neither the UNKEY key, nor the
// kept PTT, nor the tuning keys.
for (const owed of owedVariants) {
  test(`portrait, ${owed.name} release: the restoring line moves no key`, async ({ page }) => {
    const prepared = await prepare(page);
    await page.setViewportSize({ width: 390, height: 844 });
    prepared.setManaged(owed.managed);
    prepared.setState(mockState);
    await page.goto('/');
    await settled(page);
    await expect(page.locator(owed.unkey), `portrait/${owed.name}: the state's UNKEY is missing`).toBeVisible();
    await expect(page.locator(owed.other), `portrait/${owed.name}: the other state's UNKEY shows`).toHaveCount(0);
    if (owed.name === 'owed-on-air') {
      await expect(page.locator('.ptt-fab'),
        `portrait/${owed.name}: an idle PTT shows while the radio reports transmit`).toHaveCount(0);
    }
    const variantKeys = {
      unkey: owed.unkey,
      ptt: '.ptt-fab',
      tuneStep: '.m-tune-step',
      tuneDown: '.m-tuning-strip .m-tune-btn >> nth=1',
    };
    const variantBaseline = await measureKeys(page, variantKeys);
    await prepared.sendControl(RECOVERING_EVENT);
    await expect(page.getByTestId('rx-audio-restoring')).toBeVisible({ timeout: 5_000 });
    expectBoxesUnmoved(variantBaseline, await measureKeys(page, variantKeys), `portrait/${owed.name}-restoring`);
    await prepared.sendControl(LIVE_EVENT);
    await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);
  });
}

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
  await prepared.sendControl(RECOVERING_EVENT);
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
  await prepared.sendControl(LIVE_EVENT);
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
  await expect(failure.getByText(/Retry is not available/)).toBeVisible();
  expectBoxesUnmoved(baseline, await measureKeys(page, LANDSCAPE_KEYS), 'landscape/failure-refusal');
  await expectScopeMessageClear(page, failure, 'rx-audio-restore-failed', 'landscape/failure-refusal');

  // Connection loss wins over both audio lines.
  prepared.setState(disconnectedWithFailureState);
  await page.goto('/');
  await settled(page);
  const linkLine = page.getByTestId('radio-link-line');
  await expect(linkLine).toBeVisible();
  await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
  await prepared.sendControl(RECOVERING_EVENT);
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

/* ── MOR-6056 web part, the new portrait place ──────────────────────────
   The finding behind the move: in portrait the line stood over the TOP of
   the panorama and covered the panorama's own Resume button and its
   disconnected message. Now the line rides the panorama's LOWER edge over
   the waterfall, takes no layout space, and sticks to the top edge of the
   scroll area once the panorama has scrolled away. */

const PORTRAIT_VIEWPORTS = [
  { width: 390, height: 844 },
  { width: 360, height: 740 },
] as const;

for (const viewport of PORTRAIT_VIEWPORTS) {
  test(`portrait ${viewport.width}x${viewport.height}: the lines ride the lower edge of the waterfall and stick to the scroll top`, async ({ page }) => {
    const prepared = await prepare(page);
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    await page.goto('/');
    await settled(page);
    await expect(page.locator('.m-layout')).toBeVisible();

    // Restoring.
    await prepared.sendControl(RECOVERING_EVENT);
    const restoring = page.getByTestId('rx-audio-restoring');
    await expect(restoring).toBeVisible({ timeout: 5_000 });
    await expectLineAtLowerEdge(page, restoring, `portrait ${viewport.width}/restoring`);
    await prepared.sendControl(LIVE_EVENT);
    await expect(restoring).toHaveCount(0);

    // Failure with Retry, then the refusal state (which may wrap and grow
    // the line — still at most 80 px, still flush with the lower edge).
    prepared.setState(failureState);
    await page.goto('/');
    await settled(page);
    const failure = page.getByTestId('rx-audio-restore-failed');
    await expect(failure).toBeVisible();
    await expectLineAtLowerEdge(page, failure, `portrait ${viewport.width}/failure`);
    await failure.getByRole('button').click();
    await expect(failure.getByText(/Retry is not available/)).toBeVisible();
    await expectLineAtLowerEdge(page, failure, `portrait ${viewport.width}/failure-refusal`);

    // The scrolled case: the line sticks to the top edge of the scroll
    // area and every key can be scrolled free of it.
    await expectLineStickyAtTop(page, viewport, 'rx-audio-restore-failed', `portrait ${viewport.width}/scrolled`);

    // Link loss, back at the top of the scroll area.
    prepared.setState(disconnectedWithFailureState);
    await page.goto('/');
    await settled(page);
    const linkLine = page.getByTestId('radio-link-line');
    await expect(linkLine).toBeVisible();
    await expectLineAtLowerEdge(page, linkLine, `portrait ${viewport.width}/link-loss`);
    await expectLineStickyAtTop(page, viewport, 'radio-link-line', `portrait ${viewport.width}/link-loss-scrolled`);
  });

  // One test per divider position: each walks six page loads, and all three in
  // one test ran past its time limit on a busy runner.
  for (const divider of ['default', 'bottom', 'top'] as const) {
    test(`portrait ${viewport.width}x${viewport.height}, divider at ${divider}: the panorama's message and its Resume stay clear of every line`, async ({ page }) => {
      const prepared = await prepare(page);
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      const at = `portrait ${viewport.width}/divider-${divider}`;
      // A panorama message WITHOUT a button (the disconnected message the
      // stub's missing stream draws), with each of the three lines.
      prepared.setState(mockState);
      await page.goto('/');
      await settled(page);
      if (divider !== 'default') await dragDividerTo(page, divider);
      await expect(page.locator('.spectrum-area .scope-disconnected-overlay, .scope-message-layer .scope-disconnected-overlay').first(),
        `${at}: the no-button panorama message is missing`).toBeVisible();
      await prepared.sendControl(RECOVERING_EVENT);
      const restoring = page.getByTestId('rx-audio-restoring');
      await expect(restoring).toBeVisible({ timeout: 5_000 });
      await expectScopeMessageClearPortrait(page, restoring, 'rx-audio-restoring', `${at}/restoring`);
      await prepared.sendControl(LIVE_EVENT);
      await expect(restoring).toHaveCount(0);

      prepared.setState(failureState);
      await page.goto('/');
      await settled(page);
      const failure = page.getByTestId('rx-audio-restore-failed');
      await expect(failure).toBeVisible();
      await expectScopeMessageClearPortrait(page, failure, 'rx-audio-restore-failed', `${at}/failure`);

      prepared.setState(disconnectedWithFailureState);
      await page.goto('/');
      await settled(page);
      const linkLine = page.getByTestId('radio-link-line');
      await expect(linkLine).toBeVisible();
      await expectScopeMessageClearPortrait(page, linkLine, 'radio-link-line', `${at}/link-loss`);

      // A panorama message WITH a button — the radio keeps its panorama
      // off (MOR-5640). Resume is hit at its centre with each line.
      prepared.setState(hiddenScopeState);
      await page.goto('/');
      await settled(page);
      await expect(page.getByTestId('scope-hidden-overlay')).toBeVisible();
      await prepared.sendControl(RECOVERING_EVENT);
      await expect(restoring).toBeVisible({ timeout: 5_000 });
      await expectScopeMessageClearPortrait(page, restoring, 'rx-audio-restoring', `${at}/button-restoring`);
      await expectTurnOnClear(page, 'rx-audio-restoring', `${at}/button-restoring`);
      await prepared.sendControl(LIVE_EVENT);

      prepared.setState(hiddenScopeWithFailureState);
      await page.goto('/');
      await settled(page);
      await expect(failure).toBeVisible();
      await expectScopeMessageClearPortrait(page, failure, 'rx-audio-restore-failed', `${at}/button-failure`);
      await expectTurnOnClear(page, 'rx-audio-restore-failed', `${at}/button-failure`);

      prepared.setState(disconnectedHiddenScopeState);
      await page.goto('/');
      await settled(page);
      await expect(linkLine).toBeVisible();
      // Under a lost link the panel may show the hidden message with its
      // Resume or fall back to the disconnected message; whichever shows
      // must be clear of the line.
      await expectScopeMessageClearPortrait(page, linkLine, 'radio-link-line', `${at}/button-link-loss`);
      if ((await page.getByTestId('scope-turn-on').count()) > 0) {
        await expectTurnOnClear(page, 'radio-link-line', `${at}/button-link-loss`);
      }
    });
  }
}

test('portrait: no status line covers a button or the frequency', async ({ page }) => {
  const prepared = await prepare(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-layout')).toBeVisible();

  // Baseline: no line shown — collect every visible control and the
  // frequency display and note which of them a hit test finds.
  await expect(page.getByTestId('radio-link-line')).toHaveCount(0);
  await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
  await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);
  const baseline = await collectControls(page);
  expect(baseline.length, 'portrait: the collected control list is suspiciously short')
    .toBeGreaterThanOrEqual(8);
  expect(baseline.some((control) => control.kind === 'frequency'),
    'portrait: the frequency display was not collected').toBe(true);

  // Restoring.
  await prepared.sendControl(RECOVERING_EVENT);
  await expect(page.getByTestId('rx-audio-restoring')).toBeVisible({ timeout: 5_000 });
  await expectNoControlCovered(page, 'rx-audio-restoring', baseline, 'portrait/restoring');
  await prepared.sendControl(LIVE_EVENT);
  await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);

  // Failure with Retry, then the longer refusal text after Retry.
  prepared.setState(failureState);
  await page.goto('/');
  await settled(page);
  const failure = page.getByTestId('rx-audio-restore-failed');
  await expect(failure).toBeVisible();
  await expectNoControlCovered(page, 'rx-audio-restore-failed', baseline, 'portrait/failure');
  await failure.getByRole('button').click();
  await expect(failure.getByText(/Retry is not available/)).toBeVisible();
  await expectNoControlCovered(page, 'rx-audio-restore-failed', baseline, 'portrait/failure-refusal');

  // Connection loss, with the stale veil up: controls the veil makes inert
  // on purpose are compared by box only — the summary names them.
  prepared.setState(mockDisconnectedState);
  await page.goto('/');
  await settled(page);
  await expect(page.getByTestId('radio-link-line')).toBeVisible();
  await expect(page.locator('.m-layout'))
    .toHaveAttribute('data-link-fault', 'radio-silent', { timeout: 10_000 });
  await expectNoControlCovered(page, 'radio-link-line', baseline, 'portrait/link-loss', { veil: true });
});

// The owed-release variants (MOR-6189): 'owed-on-air' shows UNKEY in
// the FAB's place, 'owed' beside a kept PTT in the strip. Each variant
// collects its own no-line baseline — the UNKEY key and the kept PTT
// join the collected controls like any other — and the restoring line
// must cover nothing in either.
for (const owed of owedVariants) {
  test(`portrait, ${owed.name} release: no status line covers a button or the frequency`, async ({ page }) => {
    const prepared = await prepare(page);
    await page.setViewportSize({ width: 390, height: 844 });
    prepared.setState(mockState);
    prepared.setManaged(owed.managed);
    await page.goto('/');
    await settled(page);
    await expect(page.locator(owed.unkey), `portrait/${owed.name}: the state's UNKEY is missing`).toBeVisible();
    await expect(page.locator(owed.other), `portrait/${owed.name}: the other state's UNKEY shows`).toHaveCount(0);
    const variantBaseline = await collectControls(page);
    expect(variantBaseline.length, `portrait/${owed.name}: the collected control list is suspiciously short`)
      .toBeGreaterThanOrEqual(8);
    await prepared.sendControl(RECOVERING_EVENT);
    await expect(page.getByTestId('rx-audio-restoring')).toBeVisible({ timeout: 5_000 });
    await expectNoControlCovered(page, 'rx-audio-restoring', variantBaseline, `portrait/${owed.name}-restoring`);
    await prepared.sendControl(LIVE_EVENT);
    await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);
  });
}

test('landscape: no status line covers a button or the frequency', async ({ page }) => {
  const prepared = await prepare(page);
  await page.setViewportSize({ width: 844, height: 390 });
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-landscape')).toBeVisible();

  await expect(page.getByTestId('radio-link-line')).toHaveCount(0);
  await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
  await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);
  const baseline = await collectControls(page);
  expect(baseline.length, 'landscape: the collected control list is suspiciously short')
    .toBeGreaterThanOrEqual(8);
  expect(baseline.some((control) => control.kind === 'frequency'),
    'landscape: the frequency display was not collected').toBe(true);

  // Restoring.
  await prepared.sendControl(RECOVERING_EVENT);
  await expect(page.getByTestId('rx-audio-restoring')).toBeVisible({ timeout: 5_000 });
  await expectNoControlCovered(page, 'rx-audio-restoring', baseline, 'landscape/restoring');
  await prepared.sendControl(LIVE_EVENT);
  await expect(page.getByTestId('rx-audio-restoring')).toHaveCount(0);

  // Failure with Retry, then the longer refusal text after Retry.
  prepared.setState(failureState);
  await page.goto('/');
  await settled(page);
  const failure = page.getByTestId('rx-audio-restore-failed');
  await expect(failure).toBeVisible();
  await expectNoControlCovered(page, 'rx-audio-restore-failed', baseline, 'landscape/failure');
  await failure.getByRole('button').click();
  await expect(failure.getByText(/Retry is not available/)).toBeVisible();
  await expectNoControlCovered(page, 'rx-audio-restore-failed', baseline, 'landscape/failure-refusal');

  // Connection loss, with the stale veil up: controls the veil makes inert
  // on purpose are compared by box only — the summary names them.
  prepared.setState(mockDisconnectedState);
  await page.goto('/');
  await settled(page);
  await expect(page.getByTestId('radio-link-line')).toBeVisible();
  await expect(page.locator('.m-landscape'))
    .toHaveAttribute('data-link-fault', 'radio-silent', { timeout: 10_000 });
  await expectNoControlCovered(page, 'radio-link-line', baseline, 'landscape/link-loss', { veil: true });
});

test('landscape: no status line covers the scope message button', async ({ page }) => {
  const prepared = await prepare(page);
  await page.setViewportSize({ width: 844, height: 390 });

  // A scope message with a button — the radio keeps its panorama off
  // (MOR-5640). The message's own "resume"-class button is a control like
  // any other: collected in this state's own no-line baseline, then proven
  // reachable and uncovered while the failure line stands.
  prepared.setState(hiddenScopeState);
  await page.goto('/');
  await settled(page);
  await expect(page.getByTestId('scope-hidden-overlay')).toBeVisible();
  await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
  const messageBaseline = await collectControls(page);
  expect(messageBaseline.some((control) => /resume|turn/i.test(control.name)),
    'landscape/button-message: the scope message button was not collected').toBe(true);
  prepared.setState(hiddenScopeWithFailureState);
  await page.goto('/');
  await settled(page);
  await expect(page.getByTestId('rx-audio-restore-failed')).toBeVisible();
  await expect(page.getByTestId('scope-hidden-overlay')).toBeVisible();
  await expectNoControlCovered(page, 'rx-audio-restore-failed', messageBaseline,
    'landscape/button-message');
});

/* ── MOR-6056 web part, the refusal sweep ─────────────────────────────
   The finding behind the fix: after a refused Retry the portrait
   failure line grew to 126.4 px (message row, button row, a two-line
   refusal) and covered the panorama's resize handle; the room under
   the S-meter bar is about 107 px — so the line moved to the lower edge
   of the panorama over the waterfall. The Russian and Japanese refusal
   texts are longer or shorter than the English ones and were never
   measured. The sweep below takes every refusal text in every shipped
   language, portrait and landscape, on the two narrowest supported
   phone geometries each, and proves the line covers no control and
   Retry stays reachable — and in the phone geometries that the line
   keeps its new place: at most 80 px tall, flush with the panorama's
   lower edge.

   Every case walks one REAL Retry — the mock refuses it as
   `not_applicable` and the shown text is asserted against the locale
   catalog. The other four refusal texts are then set directly on the
   refusal span and measured in place: same element, same fonts, same
   CSS — walking sixty real refusals instead would make the suite slow
   without testing anything extra. */

const REFUSAL_KEYS = [
  ['unsupported', 'core.statusbar.audio.retryUnsupported'],
  ['not_applicable', 'core.statusbar.audio.retryNotApplicable'],
  ['transmitting', 'core.statusbar.audio.retryTransmitting'],
  ['refused', 'core.statusbar.audio.retryRefused'],
  ['failed', 'core.statusbar.audio.retryFailed'],
] as const;

const REFUSAL_LOCALES = [
  ['en-US', enUS],
  ['ru-RU', ruRU],
  ['ja-JP', jaJP],
] as const;

const REFUSAL_VIEWPORTS = [
  { label: 'portrait 390x844', width: 390, height: 844, landscape: false },
  { label: 'portrait 360x740', width: 360, height: 740, landscape: false },
  { label: 'landscape 844x390', width: 844, height: 390, landscape: true },
  { label: 'landscape 667x375', width: 667, height: 375, landscape: true },
] as const;

for (const [locale, catalog] of REFUSAL_LOCALES) {
  for (const viewport of REFUSAL_VIEWPORTS) {
    test(`${locale} ${viewport.label}: no refusal text covers a control`, async ({ page }) => {
      const prepared = await prepare(page, { locale });
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto('/');
      await settled(page);
      await expect(page.locator(viewport.landscape ? '.m-landscape' : '.m-layout')).toBeVisible();

      // Baseline without the line.
      await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
      const baseline = await collectControls(page);
      expect(baseline.length,
        `${locale} ${viewport.label}: the collected control list is suspiciously short`)
        .toBeGreaterThanOrEqual(8);

      // The failure line with a real refused Retry (not_applicable).
      prepared.setState(failureState);
      await page.goto('/');
      await settled(page);
      const failure = page.getByTestId('rx-audio-restore-failed');
      await expect(failure).toBeVisible();
      const retry = failure.getByRole('button');
      const retriesBefore = prepared.commands.filter((name) => name === 'audio_retry').length;
      await retry.click();
      await expect.poll(() => prepared.commands.filter((name) => name === 'audio_retry').length)
        .toBe(retriesBefore + 1);
      const refusal = page.getByTestId('rx-audio-restore-refusal');
      await expect(refusal).toHaveText(catalog['core.statusbar.audio.retryNotApplicable']);

      for (const [reason, key] of REFUSAL_KEYS) {
        const label = `${locale} ${viewport.label}/refusal-${reason}`;
        // The first iteration re-sets the text the real Retry already
        // showed; the rest measure the remaining catalog texts in place.
        await refusal.evaluate((el, value) => { el.textContent = value; }, catalog[key]);
        await expectNoControlCovered(page, 'rx-audio-restore-failed', baseline, label);
        // In the phone geometries the line keeps its new place at the
        // panorama's lower edge, at most 80 px tall even with the
        // longest text.
        if (!viewport.landscape) {
          await expectLineAtLowerEdge(page, failure, label);
        }
        // Retry itself stays hittable at its centre with this text.
        const retryHittable = await retry.evaluate((el) => {
          const r = el.getBoundingClientRect();
          return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === el;
        });
        expect(retryHittable, `${label}: Retry is not reachable at its centre`).toBe(true);
        // MOR-6056 web part: the height cap reads the REAL content (the
        // box above, scrollHeight here) — a fixed max-height on the host
        // would hide an overflow instead of failing this.
        if (!viewport.landscape) {
          const contentHeight = await failure.evaluate((el) => el.scrollHeight);
          expect(contentHeight, `${label}: the line's content is taller than 80 px`)
            .toBeLessThanOrEqual(80 + 0.5);
        }
      }

      // MOR-6056 web part: EVERY line's height, not only the failure
      // line's — the restoring line and the link-loss line in this
      // language and geometry, capped at 80 px like the failure line.
      if (!viewport.landscape) {
        const measureLine = async (testId: string, label: string): Promise<void> => {
          const line = page.getByTestId(testId);
          await expect(line, `${label}: the line is not showing`).toBeVisible({ timeout: 5_000 });
          const box = (await line.boundingBox())!;
          const contentHeight = await line.evaluate((el) => el.scrollHeight);
          expect(box.height, `${label}: the line is taller than 80 px`)
            .toBeLessThanOrEqual(80 + 0.5);
          expect(contentHeight, `${label}: the line's content is taller than 80 px`)
            .toBeLessThanOrEqual(80 + 0.5);
        };
        // The failure line's FIRST state too: its own message beside Retry,
        // before any Retry was pressed. The sweep above measured the refusal
        // texts only; the message is a text of its own (ru-RU at 360 px:
        // 74.4 px of the 80, against 56 px in the other five cases). The
        // message's text and Retry's are asserted against the locale
        // catalog, so the height belongs to this language, not to a
        // fallback.
        prepared.setState(failureState);
        await page.goto('/');
        await settled(page);
        const failureLabel = `${locale} ${viewport.label}/failure-message`;
        const failureMessage = page.getByTestId('rx-audio-restore-message');
        await expect(failureMessage, `${failureLabel}: the message is not showing`).toBeVisible();
        await expect(failureMessage, `${failureLabel}: the message is not the locale's text`)
          .toHaveText(catalog['core.statusbar.audio.restoreFailed']);
        await expect(page.getByTestId('rx-audio-restore-refusal')).toHaveCount(0);
        await expect(failure.getByRole('button'), `${failureLabel}: Retry is not the locale's text`)
          .toHaveText(catalog['core.statusbar.audio.retry']);
        await measureLine('rx-audio-restore-failed', failureLabel);
        prepared.setState(mockState);
        await page.goto('/');
        await settled(page);
        await prepared.sendControl(RECOVERING_EVENT);
        await measureLine('rx-audio-restoring', `${locale} ${viewport.label}/restoring`);
        prepared.setState(disconnectedWithFailureState);
        await page.goto('/');
        await settled(page);
        await measureLine('radio-link-line', `${locale} ${viewport.label}/link-loss`);
      }
    });
  }
}

/* ── MOR-6056 web part, Retry's place ─────────────────────────────────
   Portrait: Retry is pinned to the line's right edge and its right edge
   does not move between the message, the pending wait, the refusal and
   the return to the message after the refusal's 5 s self-dismiss; a focus
   held on the button survives the refusal→message swap — the button
   element is never re-created (the message↔refusal swap re-orders by CSS
   `order`, not a DOM move). The pending wait is a certain state, not a
   clock race: the mock holds the audio_retry response until the test
   releases it. (Chromium blurs a button the moment it becomes disabled,
   so the focus proof runs over the states where the button is enabled —
   the refusal and the restored message — never the pending wait.)
   Landscape: text and Retry stand together, Retry right of the text in
   the message state and the refusal state alike. */

test("portrait: Retry's right edge and focus never move between the states", async ({ page }) => {
  const prepared = await prepare(page, { holdRetry: true });
  await page.setViewportSize({ width: 390, height: 844 });
  prepared.setState(failureState);
  await page.goto('/');
  await settled(page);
  const failure = page.getByTestId('rx-audio-restore-failed');
  await expect(failure).toBeVisible();
  const retry = failure.getByRole('button');
  const rightEdge = async (): Promise<number> => {
    const box = (await retry.boundingBox())!;
    return box.x + box.width;
  };

  // The message state.
  await expect(page.getByTestId('rx-audio-restore-message')).toBeVisible();
  const messageEdge = await rightEdge();

  // The pending wait: the mock holds the response, so the button stays
  // disabled until releaseRetries() — same right edge. (A disabled button
  // cannot hold focus in Chromium; the focus proof comes below.)
  await retry.click();
  await expect(retry, 'portrait: Retry is not disabled while its answer is out').toBeDisabled();
  const pendingEdge = await rightEdge();

  // The refusal: the response arrives, the refusal text replaces the
  // message — Retry's right edge does not move, and a focus put on the
  // button now is the focus the swap below must keep.
  prepared.releaseRetries();
  await expect(page.getByTestId('rx-audio-restore-refusal')).toBeVisible();
  await expect(retry).toBeEnabled();
  const refusalEdge = await rightEdge();
  await retry.focus();
  await expect(retry, 'portrait/refusal: Retry cannot take the focus').toBeFocused();

  // After the refusal's 5 s self-dismiss the message with Retry comes
  // back — same right edge, and the button kept its focus through the
  // refusal→message swap (same element, never re-created).
  await expect(page.getByTestId('rx-audio-restore-refusal'),
    'portrait: the refusal did not dismiss itself').toHaveCount(0, { timeout: 8_000 });
  await expect(page.getByTestId('rx-audio-restore-message')).toBeVisible();
  const restoredEdge = await rightEdge();
  await expect(retry, 'portrait/restored: the swap back to the message cost Retry its focus')
    .toBeFocused();

  for (const [state, edge] of [
    ['pending', pendingEdge],
    ['refusal', refusalEdge],
    ['restored', restoredEdge],
  ] as const) {
    expect(Math.abs(edge - messageEdge),
      `portrait: Retry's right edge moved between the message and the ${state} state`
        + ` (${edge.toFixed(2)} vs ${messageEdge.toFixed(2)})`)
      .toBeLessThanOrEqual(0.5);
  }
});

test('landscape: Retry stands right of the text in the message and the refusal state', async ({ page }) => {
  const prepared = await prepare(page);
  await page.setViewportSize({ width: 844, height: 390 });
  prepared.setState(failureState);
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-landscape')).toBeVisible();
  const failure = page.getByTestId('rx-audio-restore-failed');
  await expect(failure).toBeVisible();
  const retry = failure.getByRole('button');

  // The message state: text left of Retry.
  const message = page.getByTestId('rx-audio-restore-message');
  await expect(message).toBeVisible();
  const messageBox = (await message.boundingBox())!;
  let retryBox = (await retry.boundingBox())!;
  expect(retryBox.x, 'landscape: Retry is not right of the message text')
    .toBeGreaterThanOrEqual(messageBox.x + messageBox.width - 0.5);

  // The refusal state: the refusal text replaces the message, Retry still
  // stands right of the text (CSS `order`, the button never moved).
  await retry.click();
  const refusal = page.getByTestId('rx-audio-restore-refusal');
  await expect(refusal).toBeVisible();
  const refusalBox = (await refusal.boundingBox())!;
  retryBox = (await retry.boundingBox())!;
  expect(retryBox.x, 'landscape: Retry is not right of the refusal text')
    .toBeGreaterThanOrEqual(refusalBox.x + refusalBox.width - 0.5);
});

/* ── MOR-6056 web part: the transmit warning above the pinned line ────
   In portrait the TX-fault warning (`instruments.txFaultRecovery()`, the
   shared wiring's one line) stands in the page flow right after the
   panorama and appears by itself. With the page scrolled, the pinned
   failure line (`.m-line-overlay`, z-index 20) could cover it. The
   warning is now painted above the line whenever the two meet — same
   box, same size, same taps. The fault arrives the way the server brings
   it: the `managed_transmit_changed` event makes the app re-read the
   managed-transmit document, which then reports the failed release — no
   reload, so the scroll stays where the test put it. The reference
   heights cannot scroll the panorama away, so the window is lowered to
   500 px (the scrolled case above) and the page is scrolled exactly far
   enough to put the warning's place under the pinned line. */

// A release still owed after a failed release: `projectManagedTx` reads
// `lastError` (no notice code) as a fault, the phase is 'failed'.
const managedFault = {
  ...managedRx,
  managedTransmit: { ...managedRx.managedTransmit, releaseRequired: true, lastError: 'release_failed' },
};

for (const viewport of PORTRAIT_VIEWPORTS) {
  test(`portrait ${viewport.width}x${viewport.height}: the transmit warning is painted above the pinned failure line`, async ({ page }) => {
    const prepared = await prepare(page);
    await page.setViewportSize({ width: viewport.width, height: 500 });
    prepared.setState(failureState);
    await page.goto('/');
    await settled(page);
    const failure = page.getByTestId('rx-audio-restore-failed');
    await expect(failure).toBeVisible();
    await expect(page.getByTestId('tx-fault-recovery')).toHaveCount(0);

    // The page scrolls so that the warning's place — the panorama's lower
    // edge, where the flow continues — sits 30 px below the top of the
    // scroll area, inside the failure line that pins there (the line pins
    // once the panorama has scrolled up by its own height).
    const content = page.locator('.m-content');
    const WARNING_PLACE_UNDER_TOP = 30;
    await content.evaluate((el, top) => { el.scrollTop = 260 - top; }, WARNING_PLACE_UNDER_TOP);
    const scrolled = await content.evaluate((el) => el.scrollTop);
    expect(scrolled, 'portrait: the page did not scroll far enough to pin the line')
      .toBeGreaterThanOrEqual(260 - WARNING_PLACE_UNDER_TOP - 1);
    const contentBox = (await content.boundingBox())!;
    await expect.poll(async () => (await failure.boundingBox())!.y,
      { message: 'portrait: the failure line did not pin at the top edge of the scroll area', timeout: 2_000 })
      .toBeCloseTo(contentBox.y, 0);

    // The fault arrives with the page left scrolled.
    prepared.setManaged(managedFault);
    await prepared.sendControl({ type: 'event', name: 'managed_transmit_changed' });
    const warning = page.getByTestId('tx-fault-recovery');
    await expect(warning).toBeVisible();
    const note = page.getByTestId('tx-fault-reset-blocked');
    await expect(note).toHaveText(enUS['core.rxTx.fault.recoveryPending']);

    // In the flow, right after the panorama: the warning did not move (the
    // panorama is measured again — the browser keeps the scrolled view
    // anchored when the content grows above it).
    const spectrumNow = (await page.locator('.m-spectrum').boundingBox())!;
    const warningBox = (await warning.boundingBox())!;
    expect(Math.abs(warningBox.y - (spectrumNow.y + spectrumNow.height)),
      'portrait: the transmit warning left its place after the panorama').toBeLessThanOrEqual(0.5);

    // The centre of its text lies inside the line's box, and the hit
    // there gives the warning, not the line.
    const probe = await note.evaluate((el, lineSel) => {
      const r = el.getBoundingClientRect();
      const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
      const line = document.querySelector(lineSel);
      const lineRect = line ? line.getBoundingClientRect() : null;
      return {
        centreY: r.y + r.height / 2,
        underLine: lineRect !== null && r.y + r.height / 2 >= lineRect.y && r.y + r.height / 2 <= lineRect.y + lineRect.height,
        hitIsLine: hit !== null && hit.closest(lineSel) !== null,
        hitIsWarning: hit !== null && (hit === el || el.contains(hit)),
      };
    }, '[data-testid="rx-audio-restore-failed"]');
    expect(probe.underLine, 'portrait: the warning\'s text centre is not under the line — the case proves nothing').toBe(true);
    expect(probe.hitIsWarning,
      'portrait: the pinned status line covers the transmit warning (hit test at the centre of its text)')
      .toBe(true);
    expect(probe.hitIsLine, 'portrait: the hit at the warning\'s text centre landed on the status line').toBe(false);

    // MOR-6056 web part: the warning is OPAQUE and paints the page's own
    // colour. The page behind it is the layout's gradient, whose top
    // stop is the token the warning carries: where the two can meet — the
    // first line-height of the scroll area — the page shows that colour,
    // so nothing looks different when the warning is not over the line.
    const paint = await page.evaluate(() => {
      const warning = document.querySelector('[data-testid="tx-fault-recovery"]')!;
      const pageGradient = getComputedStyle(document.querySelector('.m-layout')!).backgroundImage;
      return {
        warning: getComputedStyle(warning).backgroundColor,
        pageTopStop: /^linear-gradient\((rgba?\([^)]*\)) 0%/.exec(pageGradient)?.[1] ?? null,
      };
    });
    const warningPaint = channelsOf(paint.warning);
    expect(warningPaint && warningPaint.a, `portrait: the transmit warning is not opaque ("${paint.warning}")`).toBe(1);
    const pagePaint = paint.pageTopStop === null ? null : channelsOf(paint.pageTopStop);
    expect(pagePaint, `portrait: the page's background is not the gradient this test reads ("${paint.pageTopStop}")`).not.toBeNull();
    expect(warningPaint && { r: warningPaint.r, g: warningPaint.g, b: warningPaint.b },
      `portrait: the transmit warning does not paint the page's colour ("${paint.warning}" vs the page's top stop ${paint.pageTopStop})`)
      .toEqual(pagePaint && { r: pagePaint.r, g: pagePaint.g, b: pagePaint.b });
  });
}

/* ── MOR-6056 web part: Resume under a line with the panorama at its minimum ──
   In landscape the scope's own message sits at the bottom of the spectrum
   part. With the divider dragged fully down that part is 64 px, and the
   overlay column (bar plus a status line) reaches past it: the message
   with its Resume did not fit between the line and the divider, and a
   tap on Resume hit the line's Retry instead. One rule for every scope
   message: its top edge is at least 6 px below the lower edge of the
   column, at the column's live height; when the bottom of the spectrum
   part is already lower, the message keeps that place to the pixel (the
   DEFAULT divider boxes are pinned against 3f1fcc29e8 below). Where the
   rule pushes it, the message reaches over the divider — and Resume,
   above the divider's touch target, still takes the tap.
   Both phone landscape sizes × the divider at minimum and at default ×
   no line, the failure line and the restoring line: Resume is hit at
   its centre and the press reaches it; with the failure line Retry is
   hit at its centre and works. */

const LANDSCAPE_VIEWPORTS = [
  { width: 844, height: 390 },
  { width: 667, height: 375 },
] as const;

// The place of the message's content box (text + Resume) at the DEFAULT
// divider, as 3f1fcc29e8 draws it in landscape: its horizontal centre, top
// and height, measured with this suite's stub. Its width, and with it its
// left edge, follow the host's text font (262 px on Linux, about 268 px on
// macOS), so they are compared between the states instead of pinned.
const DEFAULT_DIVIDER_MESSAGE_PLACE: Record<string, { centreX: number; y: number; height: number }> = {
  '844x390': { centreX: 444, y: 101, height: 24 },
  '667x375': { centreX: 355.5, y: 96.5, height: 24 },
};

/** The content box of the panorama's hidden message: a Range over the overlay's children (the text and its button). */
async function scopeMessageBox(page: Page): Promise<Box> {
  const overlay = page.getByTestId('scope-hidden-overlay');
  await expect(overlay).toBeVisible();
  return overlay.evaluate((el) => {
    const range = document.createRange();
    range.selectNodeContents(el);
    const r = range.getBoundingClientRect();
    return { x: r.x, y: r.y, width: r.width, height: r.height };
  });
}

/** Drags the landscape panorama's split separator fully up: the spectrum part at its floor (64 px, 66 px where the 0.2 ratio floor is the higher one). */
async function dragLandscapeDividerToMinimum(page: Page): Promise<void> {
  const separator = page.locator('.m-ls-spectrum .spectrum-split-separator');
  const box = (await separator.boundingBox())!;
  const panelBox = (await page.locator('.m-ls-spectrum .spectrum-panel').boundingBox())!;
  const x = box.x + box.width / 2;
  await page.mouse.move(x, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(x, panelBox.y + 4, { steps: 8 });
  await page.mouse.up();
  await expect.poll(async () => (await page.locator('.m-ls-spectrum .spectrum-with-scales').boundingBox())!.height,
    { message: 'landscape: the divider did not reach the spectrum part\'s floor' })
    .toBeLessThanOrEqual(66.5);
}

/** Drags the landscape panorama's split separator fully down: the spectrum part at its ceiling (MAX_SPLIT_RATIO's 0.8 of the pane), well above its default share. */
async function dragLandscapeDividerToMaximum(page: Page): Promise<void> {
  const separator = page.locator('.m-ls-spectrum .spectrum-split-separator');
  const box = (await separator.boundingBox())!;
  const panelBox = (await page.locator('.m-ls-spectrum .spectrum-panel').boundingBox())!;
  const x = box.x + box.width / 2;
  await page.mouse.move(x, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(x, panelBox.y + panelBox.height - 4, { steps: 8 });
  await page.mouse.up();
  await expect.poll(async () => (await page.locator('.m-ls-spectrum .spectrum-with-scales').boundingBox())!.height,
    { message: 'landscape: the divider did not reach the spectrum part\'s ceiling' })
    .toBeGreaterThan(panelBox.height * 0.6);
}

/** The hit at an element's centre: what it is, relative to the element. */
async function hitAtCentre(locator: Locator) {
  return locator.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return { hitIsElement: hit !== null && (hit === el || el.contains(hit)) };
  });
}

async function trustedPressesOn(page: Page, testId: string): Promise<number> {
  return page.evaluate((id) => {
    const targets = (window as Window & { __trustedPointerTargets?: Array<{ event: string; trusted: boolean; target: string }> })
      .__trustedPointerTargets ?? [];
    return targets.filter(({ event, trusted, target }) => event === 'pointerdown' && trusted && target === id).length;
  }, testId);
}

// The divider positions: its floor (the spectrum part at 64 px), its
// default, and its ceiling (the waterfall at its 80 px floor).
const DIVIDERS = ['minimum', 'default', 'maximum'] as const;

for (const viewport of LANDSCAPE_VIEWPORTS) {
  for (const divider of DIVIDERS) {
    test(`landscape ${viewport.width}x${viewport.height}, divider at ${divider}: Resume stays reachable under every line`, async ({ page }) => {
      const prepared = await prepare(page);
      const size = `${viewport.width}x${viewport.height}`;
      await page.setViewportSize(viewport);
      await page.goto('/');
      await settled(page);
      await expect(page.locator('.m-landscape')).toBeVisible();
      if (divider === 'minimum') await dragLandscapeDividerToMinimum(page);
      if (divider === 'maximum') await dragLandscapeDividerToMaximum(page);
      const column = page.locator('.m-ls-overlay');
      const resume = page.getByTestId('scope-turn-on');
      const restoring = page.getByTestId('rx-audio-restoring');
      const expectedPlace = DEFAULT_DIVIDER_MESSAGE_PLACE[size];
      let firstStateBox: Box | null = null;

      const states = [
        { name: 'no-line', lineTestId: null as string | null,
          load: async () => { prepared.setState(hiddenScopeState); await page.goto('/'); } },
        { name: 'failure', lineTestId: 'rx-audio-restore-failed',
          load: async () => { prepared.setState(hiddenScopeWithFailureState); await page.goto('/'); } },
        { name: 'restoring', lineTestId: 'rx-audio-restoring',
          load: async () => {
            prepared.setState(hiddenScopeState);
            await page.goto('/');
            await settled(page);
            await prepared.sendControl(RECOVERING_EVENT);
            await expect(restoring).toBeVisible({ timeout: 5_000 });
          } },
      ];

      for (const state of states) {
        const label = `landscape ${size}/${divider}/${state.name}`;
        await state.load();
        await settled(page);
        await expect(page.getByTestId('scope-hidden-overlay')).toBeVisible();
        if (state.lineTestId) await expect(page.getByTestId(state.lineTestId).first()).toBeVisible({ timeout: 5_000 });
        else {
          await expect(page.getByTestId('rx-audio-restore-failed')).toHaveCount(0);
          await expect(page.getByTestId('radio-link-line')).toHaveCount(0);
          await expect(restoring).toHaveCount(0);
        }

        const box = await scopeMessageBox(page);
        const columnBox = (await column.boundingBox())!;
        const rowBox = (await page.locator('.m-ls-spectrum .spectrum-with-scales').boundingBox())!;
        console.log(`[scope-message] ${label}: x=${box.x.toFixed(1)} y=${box.y.toFixed(1)} w=${box.width.toFixed(1)} h=${box.height.toFixed(1)}`
          + ` bar=${fmtBox((await page.locator('.m-ls-bar').boundingBox())!)}`
          + ` line=${state.lineTestId ? fmtBox((await page.getByTestId(state.lineTestId).first().boundingBox())!) : '-'}`
          + ` resume=${fmtBox((await resume.boundingBox())!)}`
          + ` spectrum-row-bottom=${(rowBox.y + rowBox.height).toFixed(1)}`);
        // The rule: at least 6 px below the lower edge of the overlay column.
        expect(box.y, `${label}: the message is less than 6 px below the overlay column`)
          .toBeGreaterThanOrEqual(columnBox.y + columnBox.height + 6 - 0.5);
        if (divider === 'default') {
          // The present place: bottom-anchored 6 px above the divider, and
          // unchanged to the pixel.
          expect(Math.abs(box.y + box.height - (rowBox.y + rowBox.height - 6)),
            `${label}: the message is not 6 px above the divider`).toBeLessThanOrEqual(0.5);
          const place = { centreX: box.x + box.width / 2, y: box.y, height: box.height };
          for (const edge of ['centreX', 'y', 'height'] as const) {
            expect(Math.abs(place[edge] - expectedPlace[edge]),
              `${label}: the message's ${edge} moved from the present place (${place[edge].toFixed(2)} vs ${expectedPlace[edge].toFixed(2)})`)
              .toBeLessThanOrEqual(0.5);
          }
          // Identical with and without a line: the first state has none.
          firstStateBox ??= box;
          for (const edge of ['x', 'y', 'width', 'height'] as const) {
            expect(Math.abs(box[edge] - firstStateBox[edge]),
              `${label}: the line changed the message's ${edge} (${box[edge].toFixed(2)} vs ${firstStateBox[edge].toFixed(2)})`)
              .toBeLessThanOrEqual(0.5);
          }
        }

        // Resume: hit at its centre, and the press reaches it. (The frame
        // it asks the server with, `{"type":"enable"}` on the scope
        // channel, is not observable in this stub: the scope channel never
        // opens here — `requestPanoramaEnable` finds no connected channel
        // and sends nothing — so that is left to a run against a server.)
        const resumeHit = await hitAtCentre(resume);
        expect(resumeHit.hitIsElement, `${label}: Resume is not hit at its centre`).toBe(true);
        const pressesBefore = await trustedPressesOn(page, 'scope-turn-on');
        await resume.click();
        expect(await trustedPressesOn(page, 'scope-turn-on'),
          `${label}: the press on Resume did not reach Resume`).toBe(pressesBefore + 1);

        if (state.name === 'failure') {
          // Retry: hit at its centre and works.
          const retry = page.getByTestId('rx-audio-restore-failed').getByRole('button');
          const retryHit = await hitAtCentre(retry);
          expect(retryHit.hitIsElement, `${label}: Retry is not hit at its centre`).toBe(true);
          const retriesBefore = prepared.commands.filter((name) => name === 'audio_retry').length;
          await retry.click();
          await expect.poll(() => prepared.commands.filter((name) => name === 'audio_retry').length,
            { message: `${label}: Retry did not send its retry` }).toBe(retriesBefore + 1);
          await expect(page.getByTestId('rx-audio-restore-refusal')).toBeVisible();
          // The refusal state: the same line height, Resume still on top.
          expect((await hitAtCentre(resume)).hitIsElement, `${label}/refusal: Resume is not hit at its centre`).toBe(true);
        }
      }
    });
  }
}

/* ── MOR-6056 web part: a recovery shorter than the line's delay ──────
   The restoring line keeps its layout space while it is still
   `visibility: hidden` (its 1 s delayed appearance). The edge the layout
   publishes (`--m-header-bottom`) must count only what is VISIBLE: a
   recovery that ends before the line appears moves no scope message, and
   when the line does appear the edge follows at once.

   No clock in this test or the next one. The line's hidden first second
   is held for as long as the test needs: BEFORE the recovery event the
   test pauses the line's own `restoring-appear` animation with a style
   of its own (`holdRestoringDelay`), and the line — paused in its delay,
   at its `from` keyframe — stays `visibility: hidden` until the test
   releases it. The hidden state is read from the computed style, never
   from the time: a loaded runner can only make these tests slower, never
   fail them on their own premise. */

/**
 * Holds the restoring line in its hidden first second: a style that
 * pauses the line's `restoring-appear` animation (0 s long, 1 s delayed,
 * the `both` fill — paused in its delay it keeps its `from` keyframe,
 * `visibility: hidden`). It must stand before the line is mounted: a
 * paused animation holds the time it already made, and one mounted under
 * the style never starts. Every restoring line mounted while the style
 * stands is held; the returned function removes the style and hands the
 * animation back to the clock — its 1 s delay starts then.
 */
async function holdRestoringDelay(page: Page): Promise<() => Promise<void>> {
  const hold = await page.addStyleTag({
    content: '[data-testid="rx-audio-restoring"] { animation-play-state: paused !important; }',
  });
  return () => hold.evaluate((element) => (element as HTMLElement).remove());
}

/**
 * Lets the browser render what changed — two frames, not a clock: the
 * overlay column reports a new size from a rendering step, and a box read
 * before that is the box of the previous state.
 */
async function rendered(page: Page): Promise<void> {
  await page.evaluate(() => new Promise<void>((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));
}

test('landscape 844x390, divider at minimum: a recovery shorter than the restoring line\'s delay moves no scope message', async ({ page }) => {
  const prepared = await prepare(page);
  await page.setViewportSize({ width: 844, height: 390 });
  prepared.setState(hiddenScopeState);
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-landscape')).toBeVisible();
  await dragLandscapeDividerToMinimum(page);
  const resume = page.getByTestId('scope-turn-on');
  const restoring = page.getByTestId('rx-audio-restoring');
  await expect(page.getByTestId('scope-hidden-overlay')).toBeVisible();
  /** Resume's box once the browser has rendered the latest change. */
  const resumeBox = async (): Promise<Box> => {
    await rendered(page);
    return (await resume.boundingBox())!;
  };
  const before = await resumeBox();
  const hidden = (label: string) => expect(restoring, label).toHaveCSS('visibility', 'hidden');

  // The line's hidden first second is held from before the event.
  const release = await holdRestoringDelay(page);

  // The event arrives: the line is in the DOM, still hidden — and it keeps
  // its layout space, which must not move Resume.
  await prepared.sendControl(RECOVERING_EVENT);
  await expect(restoring).toBeAttached();
  await hidden('landscape: the restoring line is not hidden under the hold');
  const whileHidden = await resumeBox();

  // The recovery ends with the line never shown: still hidden, then gone.
  await hidden('landscape: the restoring line appeared before the recovery ended');
  await prepared.sendControl(LIVE_EVENT);
  await expect(restoring).toHaveCount(0);
  const after = await resumeBox();

  for (const [moment, box] of [['while the line is hidden', whileHidden], ['after the recovery ended', after]] as const) {
    for (const edge of ['x', 'y', 'width', 'height'] as const) {
      expect(Math.abs(box[edge] - before[edge]),
        `landscape: Resume's ${edge} moved ${moment} (${box[edge].toFixed(2)} vs ${before[edge].toFixed(2)})`).toBeLessThanOrEqual(0.5);
    }
  }

  // A longer recovery: the line mounts under the hold, the hold is
  // released, the line appears, and Resume ends below it.
  await prepared.sendControl(RECOVERING_EVENT);
  await expect(restoring).toBeAttached();
  await hidden('landscape: the restoring line of the longer recovery is not hidden under the hold');
  await release();
  await expect(restoring, 'restoring line never appeared').toBeVisible({ timeout: 5_000 });
  const lineBox = (await restoring.boundingBox())!;
  const message = await scopeMessageBox(page);
  expect(message.y, 'landscape: the message is not below the visible restoring line'
    + ` (message y=${message.y.toFixed(1)}, line bottom=${(lineBox.y + lineBox.height).toFixed(1)})`)
    .toBeGreaterThanOrEqual(lineBox.y + lineBox.height + 6 - 0.5);
  expect((await resume.boundingBox())!.y, 'landscape: Resume did not move below the visible line').toBeGreaterThan(before.y + 0.5);
});

/* ── MOR-6056 web part: the link drops during the restoring line's delay ──
   The hidden restoring line keeps its layout space, so the column already
   has the height of "bar plus a line". When the radio link drops during
   that first second the visible link-loss line replaces it at the SAME
   height: no size changes, and the removed line never fires
   `animationend`. Neither signal re-measured the column, the published
   edge stayed at the bar, and with the divider at minimum the link-loss
   line covered the scope message. The column is now measured again when a
   line is added or removed. The link drops the way the server says it —
   a full state on the control socket, no reload — while the restoring
   line is held in its hidden first second (`holdRestoringDelay` above):
   its visibility is read from the computed style right before the drop,
   so the drop falls inside the hidden second on any runner, fast or
   loaded. */
test('landscape 844x390, divider at minimum: a link loss during the restoring line\'s hidden first second moves the scope message below the link-loss line', async ({ page }) => {
  const prepared = await prepare(page);
  await page.setViewportSize({ width: 844, height: 390 });
  prepared.setState(hiddenScopeState);
  await page.goto('/');
  await settled(page);
  await expect(page.locator('.m-landscape')).toBeVisible();
  await dragLandscapeDividerToMinimum(page);
  const restoring = page.getByTestId('rx-audio-restoring');
  const linkLine = page.getByTestId('radio-link-line');
  await expect(page.getByTestId('scope-hidden-overlay')).toBeVisible();
  const before = await probeScopeMessage(page, 'radio-link-line');

  // The line's hidden first second is held from before the event, and is
  // never released: after the link drop below no restoring line is left.
  await holdRestoringDelay(page);

  // The event arrives: the line is in the DOM, still hidden.
  await prepared.sendControl(RECOVERING_EVENT);
  await expect(restoring).toBeAttached();
  await expect(restoring, 'landscape: the restoring line is not hidden under the hold').toHaveCSS('visibility', 'hidden');

  // The link drops: the link-loss line replaces the still-hidden restoring
  // line, which never fires `animationend`. (A later full state advances
  // the revision, or the client drops it as stale.)
  const linkLost = {
    ...disconnectedHiddenScopeState, revision: 2, stateRevision: 2, freshnessRevision: 2,
  };
  prepared.setState(linkLost);
  await prepared.sendControl({ type: 'state_update', data: { ...linkLost, type: 'full', data: linkLost } });
  await expect(restoring).toHaveCount(0);
  await expect(linkLine).toBeVisible();

  // The scope message that shows now lies at least 6 px below the visible
  // link-loss line — it moved down from its no-line place, stays inside the
  // viewport and is not covered — and the published edge is the line's
  // lower edge. Like the divider-at-minimum tests above, the proof of a
  // reachable message is Resume hit at its own centre: the pushed message
  // reaches over the divider, so its box centre is no place to hit-test.
  const lineBox = (await linkLine.boundingBox())!;
  const lineBottom = lineBox.y + lineBox.height;
  const label = 'landscape/link-loss-during-delay';
  const message = await probeScopeMessage(page, 'radio-link-line');
  expect(message.box.y,
    `${label}: the message is less than 6 px below the link-loss line`
    + ` (message y=${message.box.y.toFixed(1)}, line bottom=${lineBottom.toFixed(1)})`)
    .toBeGreaterThanOrEqual(lineBottom + 6 - 0.5);
  expect(message.box.y,
    `${label}: the message did not move down from its no-line place`
    + ` (${message.box.y.toFixed(2)} vs ${before.box.y.toFixed(2)})`)
    .toBeGreaterThan(before.box.y + 0.5);
  expect(message.box.y, `${label}: the message starts above the viewport`).toBeGreaterThanOrEqual(0);
  expect(message.box.x, `${label}: the message starts left of the viewport`).toBeGreaterThanOrEqual(0);
  expect(message.box.y + message.box.height, `${label}: the message runs past the viewport bottom`)
    .toBeLessThanOrEqual(message.viewport.height + 0.5);
  expect(message.box.x + message.box.width, `${label}: the message runs past the viewport right edge`)
    .toBeLessThanOrEqual(message.viewport.width + 0.5);
  expect(message.hitIsLine, `${label}: the status line covers the scope message`).toBe(false);
  // Under a lost link the panel may show the hidden message with its
  // Resume or fall back to the disconnected message; a Resume that shows
  // is hit at its centre.
  const resume = page.getByTestId('scope-turn-on');
  if ((await resume.count()) > 0) {
    expect((await hitAtCentre(resume)).hitIsElement, `${label}: Resume is not hit at its centre`).toBe(true);
  }
  const edge = await page.evaluate(() =>
    parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--m-header-bottom')));
  expect(Math.abs(edge - lineBottom),
    `landscape: the published edge is not the link-loss line's lower edge (${edge.toFixed(2)} vs ${lineBottom.toFixed(2)})`)
    .toBeLessThanOrEqual(0.5);
});

/* ── MOR-6056 web part, the message layer's background ─────────────────
   The layer over the spectrum row (`.scope-message-layer`) is mounted for
   the whole life of the landscape panel, so its dark message background
   must come with a message and leave with it: with no message nothing is
   painted over the spectrum part; with a message the dark area is the
   spectrum part exactly — right of the 44 px dB scale, above the
   frequency axis and the divider — which is the area the message itself
   covered before the layer existed (3f1fcc29e8).
   The stub has no scope stream, so neither the live scope nor the waiting
   dot is reachable here. The no-message case runs in the third state that
   is not a message, transmitting, whose transmit overlay stays inside
   `.spectrum-area` as it always did. */

/** The channels of a computed `rgb()`/`rgba()` colour; null for any other text. */
function channelsOf(colour: string): { r: number; g: number; b: number; a: number } | null {
  const match = /^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+)\s*)?\)$/.exec(colour);
  return match === null ? null : {
    r: Number(match[1]), g: Number(match[2]), b: Number(match[3]), a: match[4] === undefined ? 1 : Number(match[4]),
  };
}

/**
 * What the message layer paints: its computed background colour and the
 * box that colour covers (the layer's box less its padding — the
 * background is clipped to the content box). `background: null` when the
 * panel mounts no layer at all.
 */
async function messageLayerPaint(page: Page): Promise<{ background: string | null; painted: Box | null }> {
  const layer = page.locator('.m-ls-spectrum .scope-message-layer');
  if ((await layer.count()) === 0) return { background: null, painted: null };
  return layer.evaluate((el) => {
    const style = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    return {
      background: style.backgroundColor,
      painted: {
        x: box.x + parseFloat(style.paddingLeft), y: box.y,
        width: box.width - parseFloat(style.paddingLeft), height: box.height,
      },
    };
  });
}

// The radio transmits with no intent of its own: the scope panel's
// `transmitting` state.
const managedTxObserved = { ...managedRx, txObservation: { observedPtt: 'on' } };

// The paint test's sizes: the two phone landscape sizes, and a screen
// 640 px wide or less in landscape (an iPhone SE 1st generation) — there
// the dB scale is 0 wide and the layer must start at the spectrum part's
// left edge like the scale does, from the one value both read.
const PAINT_VIEWPORTS = [
  ...LANDSCAPE_VIEWPORTS,
  { width: 568, height: 320 },
] as const;

for (const viewport of PAINT_VIEWPORTS) {
  test(`landscape ${viewport.width}x${viewport.height}: the message layer paints its dark background only while a message shows`, async ({ page }) => {
    const prepared = await prepare(page);
    await page.setViewportSize(viewport);
    const size = `${viewport.width}x${viewport.height}`;

    // No message — the radio transmits. The transmit overlay is not a
    // message: it stays in the spectrum area, as before the layer.
    prepared.setManaged(managedTxObserved);
    prepared.setState(mockState);
    await page.goto('/');
    await settled(page);
    const txOverlay = page.locator('.m-ls-spectrum .spectrum-area .scope-tx-overlay');
    await expect(txOverlay, `${size}/no-message: the transmit overlay is missing from the spectrum area`).toBeVisible();
    await expect(page.locator('.scope-disconnected-overlay'), `${size}/no-message: a scope message shows`).toHaveCount(0);
    expect(await txOverlay.evaluate((el) => getComputedStyle(el).backgroundColor),
      `${size}/no-message: the transmit overlay's own background changed`).toBe('rgba(10, 10, 15, 0.72)');
    const quiet = await messageLayerPaint(page);
    expect(channelsOf(quiet.background ?? '')?.a,
      `${size}/no-message: the message layer paints "${quiet.background}" with no message`)
      .toBe(0);

    // The Resume message (the radio keeps its panorama off): the dark
    // background over the spectrum part, and over nothing else.
    prepared.setManaged(managedRx);
    prepared.setState(hiddenScopeState);
    await page.goto('/');
    await settled(page);
    await expect(page.getByTestId('scope-turn-on'), `${size}/resume: Resume is missing`).toBeVisible();
    const shown = await messageLayerPaint(page);
    expect(shown.background !== null && channelsOf(shown.background),
      `${size}/resume: the message layer paints nothing with a message`).toEqual({ r: 10, g: 10, b: 15, a: 0.72 });
    const areaBox = (await page.locator('.m-ls-spectrum .spectrum-area').boundingBox())!;
    expect(shown.painted, `${size}/resume: the painted area is missing`).not.toBeNull();
    for (const edge of ['x', 'y', 'width', 'height'] as const) {
      expect(Math.abs(shown.painted![edge] - areaBox[edge]),
        `${size}/resume: the dark area's ${edge} is not the spectrum part's`
          + ` (${shown.painted![edge].toFixed(1)} vs ${areaBox[edge].toFixed(1)})`).toBeLessThanOrEqual(0.5);
    }
    // The message sits where it had its place without the layer: centred
    // in the spectrum part (a 44 px offset over a 0 px scale put its
    // centre 22 px to the right).
    const messageBox = await scopeMessageBox(page);
    expect(Math.abs(messageBox.x + messageBox.width / 2 - (areaBox.x + areaBox.width / 2)),
      `${size}/resume: the message's centre is not the spectrum part's centre`
        + ` (${(messageBox.x + messageBox.width / 2).toFixed(1)} vs ${(areaBox.x + areaBox.width / 2).toFixed(1)})`).toBeLessThanOrEqual(0.5);
  });
}

/* ── MOR-6352: notices never cover PTT or UNKEY ─────────────────────
   The toast stack is click-intercepting (`pointer-events: all`,
   z-index 9999), so three notices standing together must still leave every
   transmit key hittable at its centre — in receive and while a stop is
   owed. Two states, each in portrait 390x844, 360x740 and 320x568 and
   landscape 932x430, 844x390, 667x375 and 568x320, each in en-US and ru-RU:
   - state A, receive: `txStopFailed` (error), the MOD input warning and the
     lost-microphone error together;
   - state B, a stop is owed: the page's own "unconfirmed" lamp (the hollow
     TX lamp, `global-tx-indication[data-tx="uncertain"]`), so UNKEY is
     shown — the same three notices.
   The notices arrive the way the page gets them: a `notification` frame on
   the control socket, with the real codes and params from the producers —
   no invented codes:
   - `txStopFailed`, error, no params — `browser-dependencies.ts`:
     `onStopFailed` → `emitLocalNotification('error',
     messageFromReasonCode('txStopFailed'), 'txStopFailed')`;
   - `modInputNotUsb`, warning, `{source, expected}` —
     `src/rigplane/web/mod_input_warning.py`: `send_notification_to_session`
     with `"MOD input is not USB: your voice will not go out"` and
     `{"source": "MIC", "expected": "USB"}` (the MIC value is the one the
     server's own `test_mod_input_warning.py` uses);
   - `txAudioDeviceLost`, error, `{reason}` — `audio-manager.ts`:
     `_failTxAudio` → `('error', `TX audio failed: ${reason}`,
     'txAudioDeviceLost', { reason })` with `reason:
     'microphone track ended'` (the value its own isolated test uses).
   In each state every visible PTT and every visible UNKEY control
   (`.ptt-fab`, `.m-ls-ptt`, `.m-ls-unkey`, `ptt-strip-unkey`,
   `global-tx-unkey`) is the element hit at its centre — `hitAtCentre`
   above — and the three notices are really visible with the texts the
   locale resolves. State A asserts a PTT is found, state B that an UNKEY
   is found, so the test cannot pass with nothing on the page. PTT is never
   pressed (only `elementFromPoint` probes); in state B one trusted press
   on the layout UNKEY sends exactly one `force_off` (counted on the
   managed-transmit command endpoint the station mock above records).
   In both states no notice box intersects the frequency display's box —
   the MOR-6352 step-three rule is that a notice never covers the
   frequency, in any viewport.
   Portrait only, state A: the phone shows a TUNE/ATU tune control — the
   TX chip's `.m-atu-btn` (long-press tunes the transmitter via
   `txHandlers.onAtuTune()`; `MobileRadioLayout.svelte`, capability
   `TRANSMIT_CAPABILITIES.tune`). It is a transmitter control, so with the
   three notices standing it too must be the element hit at its centre.
   Landscape shows no TUNE/ATU control at all (the bar's tune arrows step
   the receive frequency; the TX settings sheet with its TUNE key lives in
   the portrait branch only), so there is nothing to probe there.
   The test must fail when the `--m-header-bottom` term is taken out of
   `Toast.svelte`: without it the stack's `top` falls back to the chrome
   edge — landscape: onto the bar row (the overlay column is z-index 60 and
   its keys carry no z-index above the toasts' 9999, while the toasts are
   `pointer-events: all` — so the right-anchored stack covers
   `.m-ls-ptt`/`.m-ls-unkey` and the centre hit lands on the toast; the
   global centred UNKEY keeps its own 10001 lead, the bar keys do not);
   portrait: onto the header block, so a notice covers the frequency and
   the no-intersection assertion below fails. */

// The exact wire shape each producer emits (see the header above).
const TX_NOTICES = [
  { level: 'error', message: 'The station has not confirmed that transmission stopped. If the radio is still transmitting, try again or stop it on the radio.', code: 'txStopFailed', category: 'command' },
  { level: 'warning', message: 'MOD input is not USB: your voice will not go out', code: 'modInputNotUsb', params: { source: 'MIC', expected: 'USB' }, category: 'audio' },
  { level: 'error', message: 'TX audio failed: microphone track ended', code: 'txAudioDeviceLost', params: { reason: 'microphone track ended' }, category: 'command' },
] as const;

// What the three notices resolve to per locale (`core.toast.<code>` plus
// the English `reason` the template does not carry itself).
const EXPECTED_TX_NOTICE_TEXTS: Record<'en-US' | 'ru-RU', readonly string[]> = {
  'en-US': [
    'The station has not confirmed that transmission stopped. If the radio is still transmitting, try again or stop it on the radio.',
    'MOD input is MIC, not USB — your voice will not go out. Set the radio\'s MOD input to USB.',
    'Microphone disconnected — TX audio stopped — microphone track ended',
  ],
  'ru-RU': [
    'Станция не подтвердила, что передача прекращена. Если радио всё ещё передаёт, повторите или остановите передачу на самом радио.',
    'Вход MOD установлен в MIC, а не USB — голос не выйдет в эфир. Установите на радио вход MOD в USB.',
    'Микрофон отключён — TX-аудио остановлено — microphone track ended',
  ],
};

const NOTICE_VIEWPORTS = [
  { width: 390, height: 844 },
  { width: 360, height: 740 },
  { width: 320, height: 568 },
  { width: 932, height: 430 },
  { width: 844, height: 390 },
  { width: 667, height: 375 },
  { width: 568, height: 320 },
] as const;

const NOTICE_PTT_CONTROLS = ['.ptt-fab', '.m-ls-ptt'];
const NOTICE_UNKEY_CONTROLS = ['.m-ls-unkey', '[data-testid="ptt-strip-unkey"]', '[data-testid="global-tx-unkey"]'];

/** Delivers the three notices the way the page gets them. */
async function showTxNotices(prepared: Prepared): Promise<void> {
  for (const notice of TX_NOTICES) {
    await prepared.sendControl({ type: 'notification', ...notice });
  }
}

/** The three notices are really shown, reading as the locale resolves them. */
async function expectTxNotices(page: Page, label: string, locale: 'en-US' | 'ru-RU'): Promise<void> {
  await expect(page.locator('.toast'), `${label}: not all three notices are shown`).toHaveCount(3);
  const texts = (await page.locator('.toast .toast-msg').allTextContents())
    .map((text) => text.trim()).sort();
  expect(texts, `${label}: the notices do not read as sent`).toEqual([...EXPECTED_TX_NOTICE_TEXTS[locale]].sort());
}

/**
 * Every visible PTT/UNKEY control is the element hit at its centre.
 * Controls absent from the DOM or hidden in this orientation/state are
 * skipped — a hidden mount proves nothing and must not fail.
 */
async function expectNoticeKeysClear(page: Page, label: string): Promise<string[]> {
  const found: string[] = [];
  for (const selector of [...NOTICE_PTT_CONTROLS, ...NOTICE_UNKEY_CONTROLS]) {
    const candidates = page.locator(selector);
    const count = await candidates.count();
    for (let i = 0; i < count; i++) {
      const key = candidates.nth(i);
      if (!(await key.isVisible())) continue;
      found.push(selector);
      expect((await hitAtCentre(key)).hitIsElement, `${label}: the notice stack covers ${selector}`).toBe(true);
    }
  }
  return found;
}

/**
 * No notice covers the frequency: no `.toast` box intersects the frequency
 * display's box (portrait `.m-vfo-freq`, landscape `.m-ls-vfo`).
 */
async function expectNoticesClearOfFrequency(
  page: Page, orientation: 'portrait' | 'landscape', label: string,
): Promise<void> {
  const freq = page.locator(orientation === 'portrait' ? '.m-vfo-freq' : '.m-ls-vfo');
  await expect(freq, `${label}: no frequency display on the page — the test proves nothing`).toBeVisible();
  const freqBox = (await freq.boundingBox())!;
  const boxes = await page.locator('.toast').evaluateAll((els) =>
    els.map((el) => {
      const r = el.getBoundingClientRect();
      return { x: r.x, y: r.y, width: r.width, height: r.height };
    }));
  expect(boxes.length, `${label}: no notices on the page — the test proves nothing`).toBeGreaterThan(0);
  for (const box of boxes) {
    const separate = box.y + box.height <= freqBox.y + 0.5
      || box.y >= freqBox.y + freqBox.height - 0.5
      || box.x + box.width <= freqBox.x + 0.5
      || box.x >= freqBox.x + freqBox.width - 0.5;
    expect(separate, `${label}: a notice covers the frequency`).toBe(true);
  }
}

async function trustedPointerDowns(page: Page): Promise<number> {
  return page.evaluate(() => {
    const targets = (window as Window & { __trustedPointerTargets?: Array<{ event: string; trusted: boolean; target: string }> })
      .__trustedPointerTargets ?? [];
    return targets.filter(({ event, trusted }) => event === 'pointerdown' && trusted).length;
  });
}

for (const viewport of NOTICE_VIEWPORTS) {
  for (const locale of ['en-US', 'ru-RU'] as const) {
    const orientation = viewport.height > viewport.width ? 'portrait' : 'landscape';
    const atuAsserted = orientation === 'portrait' && viewport.width !== 320;
    test(`MOR-6352 ${orientation} ${viewport.width}x${viewport.height} ${locale}: notices never cover PTT, UNKEY, the frequency${atuAsserted ? ' or the ATU key' : ''}`, async ({ page }) => {
      const prepared = await prepare(page, { locale });
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      const label = `${orientation} ${viewport.width}x${viewport.height}/${locale}`;

      // State A, receive: PTT must be on the page, then the three notices.
      // PTT is never pressed — only `elementFromPoint` probes below.
      prepared.setManaged(managedRx);
      prepared.setState(mockState);
      await page.goto('/');
      await settled(page);
      await expect(page.locator(orientation === 'portrait' ? '.m-layout' : '.m-landscape'),
        `${label}/receive: the ${orientation} layout is missing`).toBeVisible();
      const ptt = page.locator(orientation === 'portrait' ? '.ptt-fab' : '.m-ls-ptt');
      await expect(ptt, `${label}/receive: no PTT on the page — the test proves nothing`).toBeVisible();
      // Portrait only: open the TX chip — its ATU key is the phone's
      // TUNE/ATU tune control (nothing like it exists in landscape).
      let atu: ReturnType<Page['locator']> | null = null;
      if (orientation === 'portrait') {
        await page.locator('.m-chip[aria-controls="m-chip-panel-tx"]').click();
        atu = page.locator('#m-chip-panel-tx .m-atu-btn');
        await expect(atu, `${label}/receive: no ATU on the page — the test proves nothing`).toBeVisible();
      }
      await showTxNotices(prepared);
      await expectTxNotices(page, `${label}/receive`, locale);
      const foundA = await expectNoticeKeysClear(page, `${label}/receive`);
      expect(foundA.some((selector) => NOTICE_PTT_CONTROLS.includes(selector)),
        `${label}/receive: no PTT was hit-tested — the test proves nothing`).toBe(true);
      if (atu && atuAsserted) {
        // 320 px is narrower than every other width in this file (360 px is the narrowest elsewhere), so three notices leave no room beside the ATU key.
        expect((await hitAtCentre(atu)).hitIsElement,
          `${label}/receive: the notice stack covers the ATU key`).toBe(true);
      }
      await expectNoticesClearOfFrequency(page, orientation, `${label}/receive`);

      // State B, a stop is owed: the page's own unconfirmed lamp, so UNKEY
      // is shown — with the same three notices standing.
      prepared.setManaged(managedOwed);
      await page.goto('/');
      await settled(page);
      const lamp = page.getByTestId('global-tx-indication');
      await expect(lamp, `${label}/owed: the unconfirmed lamp is missing`).toBeVisible();
      expect(await lamp.getAttribute('data-tx'), `${label}/owed: not the unconfirmed lamp`).toBe('uncertain');
      const unkey = page.locator(orientation === 'portrait' ? '[data-testid="ptt-strip-unkey"]' : '.m-ls-unkey');
      await expect(unkey, `${label}/owed: no UNKEY on the page — the test proves nothing`).toBeVisible();
      // Both stand on the screen whole: 320 px has no room for all strip keys.
      for (const key of [unkey, page.locator(orientation === 'portrait' ? '.ptt-fab' : '.m-ls-unkey')]) {
        const box = (await key.boundingBox())!;
        expect(box.x, `${label}/owed: a key starts outside the screen`).toBeGreaterThanOrEqual(0);
        expect(box.x + box.width, `${label}/owed: a key ends outside the screen`).toBeLessThanOrEqual(viewport.width);
      }
      await showTxNotices(prepared);
      await expectTxNotices(page, `${label}/owed`, locale);
      const foundB = await expectNoticeKeysClear(page, `${label}/owed`);
      expect(foundB.some((selector) => NOTICE_UNKEY_CONTROLS.includes(selector)),
        `${label}/owed: no UNKEY was hit-tested — the test proves nothing`).toBe(true);
      await expectNoticesClearOfFrequency(page, orientation, `${label}/owed`);

      // One trusted press on the layout UNKEY sends exactly one force_off.
      const forceOffsBefore = prepared.commands.filter((name) => name === 'force_off').length;
      const downsBefore = await trustedPointerDowns(page);
      await unkey.click();
      await expect.poll(
        () => prepared.commands.filter((name) => name === 'force_off').length,
        { message: `${label}/owed: the press on UNKEY did not send exactly one force_off` },
      ).toBe(forceOffsBefore + 1);
      expect(await trustedPointerDowns(page),
        `${label}/owed: the press did not reach UNKEY as one trusted press`).toBe(downsBefore + 1);
    });
  }
}

/* ── MOR-6322: the link-loss veil on the phone ──────────────────────────
   In portrait the whole body stands inside `.semantic-surfaces.hosted`
   (`display: contents`): the veil's filter landed on that wrapper and
   painted nothing, so a stale S-meter, panorama and keys kept full colour.
   "Effective" below means a filter on an element that generates a box. */

const VEIL = 'saturate(0.08) contrast(0.5) brightness(0.62)';

const noPanoramaCapabilities: Capabilities = {
  ...mockCapabilities,
  scope: false,
  scopeSource: null,
  capabilities: mockCapabilities.capabilities.filter((name) => name !== 'scope'),
};

/** The effective filters from the element up to the page, nearest first. */
async function effectiveFilters(locator: Locator): Promise<string[]> {
  return locator.evaluate((element) => {
    const found: string[] = [];
    for (let el: Element | null = element; el; el = el.parentElement) {
      const style = getComputedStyle(el);
      if (style.display !== 'contents' && style.filter !== 'none') found.push(style.filter);
    }
    return found;
  });
}

/** The colour actually painted at a viewport point. */
async function paintedAt(page: Page, x: number, y: number): Promise<number[]> {
  const shot = await page.screenshot({ clip: { x: Math.floor(x), y: Math.floor(y), width: 1, height: 1 } });
  return page.evaluate(async (base64) => {
    const bytes = Uint8Array.from(atob(base64), (char) => char.charCodeAt(0));
    const bitmap = await createImageBitmap(new Blob([bytes], { type: 'image/png' }));
    const context = new OffscreenCanvas(1, 1).getContext('2d')!;
    context.drawImage(bitmap, 0, 0);
    return [...context.getImageData(0, 0, 1, 1).data].slice(0, 3);
  }, shot.toString('base64'));
}

/** The page background in the gap between the first two keys of the portrait panel. */
async function backgroundBetweenKeys(page: Page): Promise<number[]> {
  const keys = page.locator('#m-chip-panel-essentials button');
  // MOR-6591: the panel is drawn twice while the page loads — without the
  // radio's capabilities, then again with them, with new key nodes at another
  // height. The mode keys exist only in the second drawing; a box read before
  // it can be of the wrong screen, or null for a key that just went.
  await expect(keys.filter({ hasText: /^\s*USB\s*$/ })).toBeVisible();
  const left = (await keys.nth(0).boundingBox())!;
  const right = (await keys.nth(1).boundingBox())!;
  expect(right.x - (left.x + left.width), 'no gap between the first two keys').toBeGreaterThanOrEqual(2);
  return paintedAt(page, (left.x + left.width + right.x) / 2, left.y + left.height / 2);
}

/** The veil maps every colour into 40…119 (0.62 × (0.25…0.75) × 255), light
 *  or dark; the page backgrounds used here lie outside that range. */
const looksVeiled = (rgb: number[]) => rgb.every((channel) => channel >= 38 && channel <= 121);

/** Opens the page with the radio link lost and waits for the veil. */
async function openVeiled(page: Page, prepared: Prepared, root: string): Promise<void> {
  prepared.setState(mockDisconnectedState);
  await page.goto('/');
  await settled(page);
  await expect(page.locator(root))
    .toHaveAttribute('data-link-fault', 'radio-silent', { timeout: 10_000 });
}

for (const { orientation, viewport, root, theme } of [
  { orientation: 'portrait', viewport: { width: 390, height: 844 }, root: '.m-layout', theme: undefined },
  { orientation: 'portrait', viewport: { width: 390, height: 844 }, root: '.m-layout', theme: 'ayu-dark' },
  { orientation: 'landscape', viewport: { width: 844, height: 390 }, root: '.m-landscape', theme: undefined },
] as const) {
  for (const panorama of [true, false]) {
    const name = `${orientation} ${panorama ? 'with' : 'without'} a panorama${theme ? `, ${theme}` : ''}`;
    test(`MOR-6322: ${name}: a lost link veils the stale parts once and never the line`, async ({ page }, testInfo) => {
      const prepared = await prepare(page, {
        theme, ...(panorama ? {} : { capabilities: noPanoramaCapabilities }),
      });
      await page.setViewportSize(viewport);
      if (orientation === 'portrait') {
        await page.goto('/');
        await settled(page);
        const live = await backgroundBetweenKeys(page);
        expect(looksVeiled(live), `${name}: the background is dimmed without a fault (${live})`).toBe(false);
      }
      await openVeiled(page, prepared, root);

      const line = page.getByTestId('radio-link-line');
      await expect(line).toBeVisible();
      // Before the checks: a run on the old rule must leave its picture too.
      await page.screenshot({
        path: testInfo.outputPath(`mor-6322-${orientation}-${panorama ? 'panorama' : 'no-panorama'}${theme ? `-${theme}` : ''}.png`),
      });
      // Nothing is painted over the line either: its own dark red shows.
      const lineBox = (await line.boundingBox())!;
      expect(await paintedAt(page, lineBox.x + 3, lineBox.y + 3), `${name}: the line lost its colour`)
        .toEqual([127, 29, 29]);
      if (orientation === 'portrait') {
        const between = await backgroundBetweenKeys(page);
        expect(looksVeiled(between), `${name}: the background between two keys is not dimmed (${between})`)
          .toBe(true);
      }
      expect(await effectiveFilters(line), `${name}: the connection-loss line is veiled`).toEqual([]);

      const stale = orientation === 'landscape'
        ? ['.m-ls-bar', '.m-ls-mode-btn', '.m-ls-ptt', ...(panorama ? ['.m-ls-spectrum'] : [])]
        : ['.m-vfo-bar', '.m-vfo-meta', '.m-smeter-bar', '.m-chip', '.m-section',
          '.m-tuning-strip', ...(panorama ? ['.m-spectrum'] : [])];
      await expect(page.locator('.m-spectrum, .m-ls-spectrum')).toHaveCount(panorama ? 1 : 0);
      for (const selector of stale) {
        expect(await effectiveFilters(page.locator(selector).first()),
          `${name}: ${selector} is not veiled exactly once`).toEqual([VEIL]);
      }
    });
  }
}

// A filter makes its element the containing block of `position: fixed`
// descendants. The dialogs below are mounted inside the portrait body.
for (const { name, open, parts } of [
  {
    name: 'the memory dialog',
    open: async (page: Page) => {
      // MOR-6204: the MEMORY chip is a dialog chip (aria-haspopup="dialog",
      // no aria-controls) that opens the Memory window directly. That
      // attribute is language-independent, unlike the chip's label.
      await page.locator('.m-chip[aria-haspopup="dialog"]').click();
      await expect(page.getByTestId('memory-window')).toBeVisible();
    },
    parts: ['[data-testid="frequency-entry-dialog-backdrop"]', '[data-testid="frequency-entry-dialog-panel"]'],
  },
  {
    name: 'the TX settings sheet',
    open: async (page: Page) => {
      await page.locator('.m-chip[aria-controls="m-chip-panel-tx"]').click();
      await page.locator('.m-tx-settings-btn').click();
    },
    parts: ['.m-sheet-backdrop', '.m-sheet'],
  },
  {
    name: 'the setup sheet',
    open: async (page: Page) => { await page.locator('.m-settings-btn').click(); },
    parts: ['.m-sheet-backdrop', '.m-sheet'],
  },
]) {
  test(`MOR-6322: portrait: ${name} keeps its place while the link is lost`, async ({ page }) => {
    const prepared = await prepare(page);
    const viewport = { width: 390, height: 844 };
    await page.setViewportSize(viewport);
    await openVeiled(page, prepared, '.m-layout');
    await open(page);

    const [backdrop, panel] = parts.map((selector) => page.locator(selector));
    await expect(panel).toBeVisible();
    expect(await backdrop.boundingBox(), `${name}: the backdrop left the viewport`)
      .toEqual({ x: 0, y: 0, ...viewport });
    // Polled: a sheet slides in.
    await expect.poll(async () => {
      const box = (await panel.boundingBox())!;
      return box.x >= 0 && box.y >= 0
        && box.x + box.width <= viewport.width + 0.5 && box.y + box.height <= viewport.height + 0.5;
    }, { message: `${name}: the panel is not fully on the screen` }).toBe(true);
    // The rest of the stale face stays veiled behind it.
    expect(await effectiveFilters(page.locator('.m-smeter-bar'))).toEqual([VEIL]);
  });
}

// The step menu is no dialog: its backdrop is what closes it, and the strip
// it stands in is veiled. Anchored to the strip, it caught no tap above it.
test('MOR-6322: portrait: a tap outside closes the step menu while the link is lost', async ({ page }) => {
  const prepared = await prepare(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await openVeiled(page, prepared, '.m-layout');

  const menu = page.locator('.m-step-picker');
  await page.locator('.m-tune-step').tap();
  await expect(menu).toBeVisible();
  const meter = (await page.locator('.m-smeter-bar').boundingBox())!;
  await page.touchscreen.tap(meter.x + meter.width / 2, meter.y + meter.height / 2);
  await expect(menu, 'the tap outside did not close the step menu').toHaveCount(0);
  // Closed again, the strip is veiled again.
  expect(await effectiveFilters(page.locator('.m-tuning-strip'))).toEqual([VEIL]);
});

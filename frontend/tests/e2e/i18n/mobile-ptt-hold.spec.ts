import { expect, test, type CDPSession, type Locator, type Page } from '@playwright/test';
import { fulfillControllerRoute, mockCapabilities, mockControllerHeartbeatAck, mockInfo, mockLocalControllerStatus, mockState } from './fixtures';
import type { Capabilities } from '../../../src/lib/types/capabilities';
import type { ServerState } from '../../../src/lib/types/state';

/**
 * MOR-3817 — a held phone PTT keeps transmitting when the phone rotates or
 * the finger slides, and stops when the finger lifts or the page is hidden.
 * Touches are real CDP touch input; PTT ON/OFF are read from the WS
 * commands the page sends, and the rendered PTT button's held class is
 * checked against them.
 *
 * Mocked exchange. The Python tests that pin the shapes this fake speaks:
 * - WS `ptt_on` / `ptt_off` admission and result `{}`:
 *   tests/test_web_managed_ptt_rejection.py
 *   (test_first_client_ptt_admits_through_the_shared_queue,
 *   test_the_holder_releases_with_ptt_off);
 * - only `cmd` frames are answered, as `ControlHandler._handle_text` dispatches only `cmd`;
 * - the WS success envelope `{type: 'response', id, ok: true, result}`:
 *   `web/handlers/control.py`, whose refusal envelope is pinned by
 *   test_second_client_ws_envelope_carries_the_conflict_message;
 * - the GET /api/v1/managed-transmit document:
 *   tests/test_managed_tx_http_route.py
 *   (test_get_projects_one_authority_snapshot_and_separate_observation).
 * This spec does not replay its own documents against the real handlers.
 */

const workspace = { version: 1, layout: 'standard', designLanguage: 'studioline', theme: 'github-light' };
const state = mockState satisfies ServerState;
const capabilities = mockCapabilities satisfies Capabilities;
const PORTRAIT = { width: 430, height: 932 };
const LANDSCAPE = { width: 932, height: 430 };

type Intent = 'rx' | 'ptt' | 'transmit';

function managedTransmitDocument(
  intent: Intent,
  extra: { releaseRequired?: boolean; observedPtt?: 'off' | 'on' | 'unknown' } = {},
) {
  return {
    schemaVersion: 1,
    sampledAt: new Date().toISOString(),
    managedTransmit: {
      status: 'available',
      intent: intent === 'ptt' ? { kind: 'ptt', owner: 'mobile-e2e-session' }
        : intent === 'transmit' ? { kind: 'transmit' } : { kind: 'rx' },
      releaseRequired: extra.releaseRequired ?? intent !== 'rx',
      lastError: null,
      lastActuation: null,
      abortErrors: [],
      tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
    },
    txObservation: { observedPtt: extra.observedPtt ?? (intent === 'rx' ? 'off' : 'on') },
  };
}

function admitted(command: string): Intent | null {
  if (command === 'ptt_on') return 'ptt';
  if (command === 'transmit_on') return 'transmit';
  if (command === 'ptt_off' || command === 'force_off') return 'rx';
  return null;
}

test.use({ hasTouch: true, isMobile: true });

/**
 * MOR-6372: optional fake-server controls. The fake keeps one
 * server-side intent and behaves like the real authority for these cases:
 * a `ptt_on` while the intent is `transmit` is refused with the
 * `web/handlers/control.py` refusal envelope (`ok: false`); `force_off`
 * always sets `rx`.
 */
interface PrepareControls {
  /** Fake intent before the page acts (a transmission started elsewhere). */
  initialIntent?: Intent;
  /** Serve an owed-release RX document with this readback (a stop is owed). */
  initialReleaseOwed?: { observedPtt: 'on' | 'off' | 'unknown' };
  /** After the first force_off, report verified RX (the release clears). */
  reportRxAfterForceOff?: boolean;
  /**
   * From the moment the page's `force_off` arrives the station still owes the
   * release and reads transmit. The fake switches before it answers, so no
   * read after the accepted stop can report receive: the page reads once and
   * nothing makes it read again.
   */
  oweReleaseAfterForceOff?: boolean;
  /** Every GET /api/v1/managed-transmit fails. */
  failReads?: boolean;
  /** GETs fail once the page's `transmit_on` POST reaches the fake. */
  failReadsAfterTransmitOn?: boolean;
  /** Latency on every managed-transmit GET (effect and response). */
  readDelayMs?: number;
  /** Latency on WS command responses (a server round trip). */
  wsDelayMs?: number;
  /** Abort the first `force_off` POST to simulate a failed stop request. */
  failFirstForceOff?: boolean;
}

/** What the page sent, in send order, plus the fake's server-side intent. */
type CommandLog = string[] & { intent(): Intent };

async function prepare(page: Page, controls: PrepareControls = {}): Promise<CommandLog> {
  const commands: string[] = [];
  let intent: Intent = controls.initialIntent ?? 'rx';
  let transmitOnPosted = false;
  let forceOffAborted = false;
  let forceOffPosted = false;
  await page.addInitScript((value) => {
    localStorage.setItem('rigplane:workspace', JSON.stringify(value));
    localStorage.setItem('rigplane.i18n.locale', 'en-US');
    const browser = window as Window & { __txStream?: MediaStream };
    Reflect.defineProperty(window, 'AudioEncoder', { configurable: true, value: undefined });
    Reflect.defineProperty(window, 'MediaStreamTrackProcessor', { configurable: true, value: undefined });
    if (!navigator.mediaDevices) {
      Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {} });
    }
    Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {
      configurable: true,
      value: async () => {
        if (!browser.__txStream) {
          const context = new AudioContext();
          const destination = context.createMediaStreamDestination();
          const oscillator = context.createOscillator();
          oscillator.connect(destination);
          oscillator.start();
          browser.__txStream = destination.stream;
        }
        return browser.__txStream.clone();
      },
    });
  }, workspace);

  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (request.method() === 'POST' && pathname === '/api/v1/managed-transmit/command') {
      const { operation } = request.postDataJSON() as { operation: string };
      commands.push(operation);
      if (operation === 'force_off') forceOffPosted = true;
      if (operation === 'force_off' && controls.failFirstForceOff === true && !forceOffAborted) {
        forceOffAborted = true;
        await route.abort('failed');
        return;
      }
      if (operation === 'transmit_on') {
        if (intent === 'ptt') {
          await route.fulfill({
            status: 409,
            contentType: 'application/json',
            body: JSON.stringify({
              ok: false,
              operation,
              result: 'rejected',
              code: 'tx_held_by_other',
            }),
          });
          return;
        }
        transmitOnPosted = true;
        // Idempotent accept, like the real authority: a second latch while
        // the intent is `transmit` stays keyed instead of refusing.
        intent = 'transmit';
        await route.fulfill({
          status: 202,
          contentType: 'application/json',
          body: JSON.stringify({ ok: true, operation, result: 'accepted' }),
        });
        return;
      }
      intent = admitted(operation) ?? intent;
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ ok: true, operation, result: 'accepted' }),
      });
      return;
    }
    if (request.method() !== 'GET') {
      if (pathname === '/api/v1/controller') return fulfillControllerRoute(route);
      await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' });
      return;
    }
    if (pathname === '/api/v1/managed-transmit') {
      const readDelay = controls.readDelayMs ?? 0;
      if (readDelay > 0) {
        await new Promise((resolve) => setTimeout(resolve, readDelay));
      }
      if (controls.failReads === true || (controls.failReadsAfterTransmitOn === true && transmitOnPosted)) {
        await route.fulfill({ status: 500, contentType: 'application/json', body: '{}' });
        return;
      }
    }
    // An owed release the station still reports as transmit (UNKEY stands in
    // PTT's place); once the page's stop arrives, the station reports
    // verified receive (PTT comes back under the finger).
    const released = controls.oweReleaseAfterForceOff === true && forceOffPosted;
    const owedNow = released || (controls.initialReleaseOwed !== undefined
      && !(controls.reportRxAfterForceOff === true && forceOffPosted));
    const owedPtt = released ? 'on' : controls.initialReleaseOwed?.observedPtt ?? 'off';
    const responses: Record<string, unknown> = {
      '/api/v1/state': state,
      '/api/v1/capabilities': capabilities,
      '/api/v1/managed-transmit': managedTransmitDocument(intent, {
        releaseRequired: owedNow || intent !== 'rx',
        observedPtt: owedNow ? owedPtt : intent === 'rx' ? 'off' : 'on',
      }),
      '/api/v1/info': mockInfo,
      '/api/v1/controller': mockLocalControllerStatus,
    };
    await route.fulfill({
      status: pathname.startsWith('/api/local/') ? 404 : 200,
      contentType: 'application/json',
      body: JSON.stringify(responses[pathname] ?? {}),
    });
  });

  await page.routeWebSocket(/.*/, (socket) => {
    const pathname = new URL(socket.url()).pathname;
    socket.onMessage((message) => {
      if (pathname !== '/api/v1/ws' || typeof message !== 'string') return;
      const frame = JSON.parse(message) as { id?: string; name?: string; type?: string };
      if (frame.type === 'controller_heartbeat') {
        socket.send(JSON.stringify(mockControllerHeartbeatAck));
        return;
      }
      if (frame.type !== 'cmd' || !frame.id || !frame.name) return;
      commands.push(frame.name);
      const wsDelay = controls.wsDelayMs ?? 0;
      if ((frame.name === 'ptt_on' || frame.name === 'ptt_off') && intent === 'transmit') {
        const refusal = JSON.stringify({
          type: 'response',
          id: frame.id,
          ok: false,
          error: 'radio_nak',
          message: 'another client is transmitting',
          code: 'tx_held_by_other',
        });
        if (wsDelay > 0) setTimeout(() => socket.send(refusal), wsDelay);
        else socket.send(refusal);
        return;
      }
      intent = admitted(frame.name) ?? intent;
      const reply = JSON.stringify({ type: 'response', id: frame.id, ok: true, result: {} });
      if (wsDelay > 0) setTimeout(() => socket.send(reply), wsDelay);
      else setTimeout(() => socket.send(reply), 0);
    });
    if (pathname === '/api/v1/ws') {
      socket.send(JSON.stringify({ type: 'state_update', data: { ...state, type: 'full', data: state } }));
    }
  });
  const log = commands as CommandLog;
  Object.defineProperty(log, 'intent', { value: () => intent, enumerable: false });
  return log;
}

async function open(page: Page, viewport: { width: number; height: number }) {
  await page.setViewportSize(viewport);
  await page.goto('/');
  await expect(page.locator('.m-layout, .m-landscape')).toBeVisible();
}

class Finger {
  private constructor(private readonly cdp: CDPSession, public x: number, public y: number) {}

  static async down(page: Page, button: Locator) {
    const box = await button.boundingBox();
    expect(box).not.toBeNull();
    const cdp = await page.context().newCDPSession(page);
    const finger = new Finger(cdp, box!.x + box!.width / 2, box!.y + box!.height / 2);
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: finger.x, y: finger.y }] });
    return finger;
  }

  async slide(dx: number, dy: number, steps = 8) {
    for (let step = 1; step <= steps; step += 1) {
      await this.cdp.send('Input.dispatchTouchEvent', {
        type: 'touchMove',
        touchPoints: [{ x: this.x + (dx * step) / steps, y: this.y + (dy * step) / steps }],
      });
    }
    this.x += dx;
    this.y += dy;
  }

  async lift() {
    await this.cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await this.cdp.detach();
  }
}

const settle = (page: Page) => page.waitForTimeout(700);

/** The one mounted PTT button (FAB in portrait, strip button in landscape) shows held or idle. */
async function expectRenderedHeld(page: Page, held: boolean) {
  const button = page.locator('.ptt-fab, .m-ls-ptt');
  if (held) await expect(button).toHaveClass(/ptt-fab-held|m-ptt-held/);
  else await expect(button).not.toHaveClass(/ptt-fab-held|m-ptt-held/);
}

/** Landscape entry requests fullscreen; the browser resizes only a normal window. */
async function rotate(page: Page, viewport: { width: number; height: number }) {
  await page.evaluate(async () => {
    if (document.fullscreenElement) await document.exitFullscreen();
  });
  await page.setViewportSize(viewport);
  await expect(page.locator(viewport === LANDSCAPE ? '.m-landscape' : '.m-layout')).toBeVisible();
}

test('a held FAB keeps transmitting through rotation and stops when the finger lifts', async ({ page }) => {
  const commands = await prepare(page);
  await open(page, PORTRAIT);
  const finger = await Finger.down(page, page.locator('.ptt-fab'));
  await expect.poll(() => commands).toEqual(['ptt_on']);
  await expectRenderedHeld(page, true);

  await rotate(page, LANDSCAPE);
  await settle(page);
  expect(commands).toEqual(['ptt_on']);
  await expectRenderedHeld(page, true);

  await rotate(page, PORTRAIT);
  await settle(page);
  expect(commands).toEqual(['ptt_on']);
  await expectRenderedHeld(page, true);

  await finger.lift();
  await expect.poll(() => commands).toEqual(['ptt_on', 'ptt_off']);
  await expectRenderedHeld(page, false);
});

test('a held landscape PTT keeps transmitting through rotation to portrait', async ({ page }) => {
  const commands = await prepare(page);
  await open(page, LANDSCAPE);
  const finger = await Finger.down(page, page.locator('.m-ls-ptt'));
  await expect.poll(() => commands).toEqual(['ptt_on']);
  await expectRenderedHeld(page, true);

  await rotate(page, PORTRAIT);
  await settle(page);
  expect(commands).toEqual(['ptt_on']);
  await expectRenderedHeld(page, true);

  await finger.lift();
  await expect.poll(() => commands).toEqual(['ptt_on', 'ptt_off']);
  await expectRenderedHeld(page, false);
});

for (const [name, viewport, selector] of [
  ['FAB', PORTRAIT, '.ptt-fab'],
  ['landscape PTT', LANDSCAPE, '.m-ls-ptt'],
] as const) {
  test(`a held ${name} keeps transmitting while the finger slides off it`, async ({ page }) => {
    const commands = await prepare(page);
    await open(page, viewport);
    const button = page.locator(selector);
    const finger = await Finger.down(page, button);
    await expect.poll(() => commands).toEqual(['ptt_on']);
    await expectRenderedHeld(page, true);

    await finger.slide(-90, -90);
    const box = await button.boundingBox();
    expect(finger.x < box!.x || finger.y < box!.y, 'the finger ends outside the button').toBe(true);
    await settle(page);
    expect(commands).toEqual(['ptt_on']);
    await expectRenderedHeld(page, true);

    await finger.lift();
    await expect.poll(() => commands).toEqual(['ptt_on', 'ptt_off']);
    await expectRenderedHeld(page, false);
  });
}

test('lifting the finger ends a held FAB press', async ({ page }) => {
  const commands = await prepare(page);
  await open(page, PORTRAIT);
  const finger = await Finger.down(page, page.locator('.ptt-fab'));
  await expect.poll(() => commands).toEqual(['ptt_on']);
  await expectRenderedHeld(page, true);
  await finger.lift();
  await expect.poll(() => commands).toEqual(['ptt_on', 'ptt_off']);
  await expectRenderedHeld(page, false);
});

test('the page becoming hidden ends a held FAB press before the finger lifts', async ({ page }) => {
  const commands = await prepare(page);
  await open(page, PORTRAIT);
  const finger = await Finger.down(page, page.locator('.ptt-fab'));
  await expect.poll(() => commands).toEqual(['ptt_on']);
  await expectRenderedHeld(page, true);

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await expect.poll(() => commands).toEqual(['ptt_on', 'ptt_off']);
  await expectRenderedHeld(page, false);

  await finger.lift();
  await settle(page);
  expect(commands).toEqual(['ptt_on', 'ptt_off']);
});

// ── MOR-6372: the page's own latch must end on PTT ──
// A press on PTT while this page's own latch is on its way or on sends the
// stop, also with stale or missing data. A transmission this page did not
// start is not touched. These tests pin the
// contract. Assertions read the fake's server-side intent ("radio is keyed
// or not") and the commands in send order, not only button classes.

/** "The station could not start transmission." must never appear here. */
const TX_START_REFUSED = 'The station could not start transmission.';

async function sendFabTaps(page: Page, holdsMs: number[], gapMs = 60) {
  const box = await page.locator('.ptt-fab').boundingBox();
  expect(box).not.toBeNull();
  const x = box!.x + box!.width / 2;
  const y = box!.y + box!.height / 2;
  const cdp = await page.context().newCDPSession(page);
  try {
    for (let i = 0; i < holdsMs.length; i += 1) {
      if (i > 0) await page.waitForTimeout(gapMs);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
      await page.waitForTimeout(holdsMs[i]);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    }
  } finally {
    await cdp.detach();
  }
}

/** One tap: 120 ms hold past the FAB's 50 ms press guard, then lift. */
async function tapFab(page: Page, holdMs = 120) {
  await sendFabTaps(page, [holdMs]);
}

/** Two 120 ms taps with a 60 ms gap inside the gesture's double-tap window. */
async function doubleTapFab(page: Page) {
  await sendFabTaps(page, [120, 120], 60);
}

async function openReadyForLatch(page: Page) {
  const firstRead = page.waitForResponse(
    (response) => response.url().includes('/api/v1/managed-transmit') && response.request().method() === 'GET',
  );
  await open(page, PORTRAIT);
  await firstRead;
  await settle(page);
}

function orderedBefore(commands: string[], first: string, second: string): boolean {
  return commands.includes(first) && commands.includes(second)
    && commands.indexOf(first) < commands.indexOf(second);
}

test('MOR-6372: a tap ends the own latch even when the readback is gone', async ({ page }) => {
  const commands = await prepare(page, { failReadsAfterTransmitOn: true, wsDelayMs: 150 });
  await openReadyForLatch(page);
  await doubleTapFab(page);
  await expect.poll(() => commands).toContain('transmit_on');
  // A second later the readback is stale; one tap must still stop the latch.
  await page.waitForTimeout(1000);
  await tapFab(page);
  await expect.poll(() => commands, { timeout: 3_000 }).toContain('force_off');
  expect(orderedBefore(commands, 'transmit_on', 'force_off')).toBe(true);
  await expect.poll(() => commands.intent(), { timeout: 2_000 }).toBe('rx');
  await expect(page.getByText(TX_START_REFUSED)).toHaveCount(0);
});

test('MOR-6372: a stop that did not arrive is repeated when the finger lifts', async ({ page }) => {
  const commands = await prepare(page, {
    failReadsAfterTransmitOn: true,
    failFirstForceOff: true,
    wsDelayMs: 150,
  });
  await openReadyForLatch(page);
  await doubleTapFab(page);
  await expect.poll(() => commands).toContain('transmit_on');
  await expect.poll(() => commands.intent()).toBe('transmit');

  await page.waitForTimeout(1000);
  await tapFab(page);
  await expect.poll(() => commands.filter((command) => command === 'force_off').length, { timeout: 3_000 }).toBeGreaterThanOrEqual(2);
  await expect.poll(() => commands.intent(), { timeout: 2_000 }).toBe('rx');
  await expect(page.getByText(TX_START_REFUSED)).toHaveCount(0);
});

for (const readDelayMs of [1_000, 5_000]) {
  test(`MOR-6372: a tap ends the own latch while the readback is ${readDelayMs} ms slow`, async ({ page }) => {
    test.setTimeout(60_000);
    const commands = await prepare(page, { readDelayMs, wsDelayMs: 150 });
    await openReadyForLatch(page);
    await doubleTapFab(page);
    await expect.poll(() => commands).toContain('transmit_on');
    await page.waitForTimeout(600);
    await tapFab(page);
    await expect.poll(() => commands, { timeout: 3_000 }).toContain('force_off');
    expect(orderedBefore(commands, 'transmit_on', 'force_off')).toBe(true);
    await expect.poll(() => commands.intent(), { timeout: 2_000 }).toBe('rx');
    await expect(page.getByText(TX_START_REFUSED)).toHaveCount(0);
  });
}

test('MOR-6372: a tap never stops a transmission started elsewhere', async ({ page }) => {
  const commands = await prepare(page, { initialIntent: 'transmit', failReads: true });
  await open(page, PORTRAIT);
  await tapFab(page);
  await settle(page);
  expect(commands).not.toContain('force_off');
  expect(commands).not.toContain('transmit_on');
  expect(commands.intent()).toBe('transmit');
});

test('MOR-6372: double tap latches, one tap stops, quick tap stays idle', async ({ page }) => {
  const commands = await prepare(page, { wsDelayMs: 150 });
  await openReadyForLatch(page);
  // Below the 50 ms press guard a tap sends nothing and ends unkeyed.
  const quick = await Finger.down(page, page.locator('.ptt-fab'));
  await page.waitForTimeout(15);
  await quick.lift();
  await settle(page);
  expect(commands).toEqual([]);
  expect(commands.intent()).toBe('rx');

  await doubleTapFab(page);
  await expect.poll(() => commands).toContain('transmit_on');
  await expect.poll(() => commands.intent()).toBe('transmit');

  await tapFab(page);
  await expect.poll(() => commands).toContain('force_off');
  expect(orderedBefore(commands, 'transmit_on', 'force_off')).toBe(true);
  await expect.poll(() => commands.intent()).toBe('rx');
  await expect(page.getByText(TX_START_REFUSED)).toHaveCount(0);
});

test('MOR-6372: space on the focused PTT ends the own latch with failed reads', async ({ page }) => {
  const commands = await prepare(page, { failReadsAfterTransmitOn: true, wsDelayMs: 150 });
  await openReadyForLatch(page);
  const button = page.locator('.ptt-fab');
  await button.focus();
  await page.keyboard.press('Space');
  await page.waitForTimeout(80);
  await page.keyboard.press('Space');
  await expect.poll(() => commands).toContain('transmit_on');
  await expect.poll(() => commands.intent()).toBe('transmit');
  // The readback is stale now; one more press must still stop the latch.
  await page.waitForTimeout(1000);
  await page.keyboard.press('Space');
  await expect.poll(() => commands, { timeout: 3_000 }).toContain('force_off');
  expect(orderedBefore(commands, 'transmit_on', 'force_off')).toBe(true);
  await expect.poll(() => commands.intent(), { timeout: 2_000 }).toBe('rx');
  await expect(page.getByText(TX_START_REFUSED)).toHaveCount(0);
});

// ── MOR-6429: a double tap in phone landscape locks without losing the key ──
// The landscape PTT used to unmount on latch, so the second tap's lift
// clicked the UNKEY that slid into its place (`transmit_on`, then
// `force_off` 30–150 ms later). Now the key stays mounted and reads
// TX LOCK like the portrait FAB. Real CDP touch input throughout — a
// synthetic click would never reproduce the lift-miss. On the old markup
// this fails three ways: TX LOCK never renders (the key is gone), the
// finger is over UNKEY at lift, and the lift sends `force_off`.
const LANDSCAPE_SMALL = { width: 667, height: 375 };

async function boxOf(page: Page, selector: string) {
  const box = await page.locator(selector).boundingBox();
  expect(box, `${selector} has no box`).not.toBeNull();
  return box!;
}

/** Double-taps the landscape PTT with real touch and latches; the finger is down when it returns. */
async function latchLandscapeHold(page: Page, firstHoldMs: number, gapMs: number) {
  const box = await boxOf(page, '.m-ls-ptt');
  const x = box.x + box.width / 2;
  const y = box.y + box.height / 2;
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
  await page.waitForTimeout(firstHoldMs);
  const heldPtt = await boxOf(page, '.m-ls-ptt');
  const heldUnkey = await boxOf(page, '.m-ls-unkey');
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  await page.waitForTimeout(gapMs);
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
  return { cdp, x, y, heldPtt, heldUnkey };
}

async function fingerOnPtt(page: Page, x: number, y: number) {
  return page.evaluate(([px, py]: [number, number]) => {
    const el = document.elementFromPoint(px, py);
    return el?.closest?.('button.m-ls-ptt') != null;
  }, [x, y] as [number, number]);
}

for (const viewport of [LANDSCAPE, LANDSCAPE_SMALL]) {
  for (const secondHoldMs of [170, 250]) {
    test(`MOR-6429: landscape ${viewport.width}x${viewport.height} double tap with a ${secondHoldMs} ms second hold locks and the lift stays on PTT`, async ({ page }) => {
      const commands = await prepare(page);
      await open(page, viewport);
      const label = `${viewport.width}x${viewport.height}/${secondHoldMs}ms`;
      const idlePtt = await boxOf(page, '.m-ls-ptt');
      const idleUnkey = await boxOf(page, '.m-ls-unkey');

      const hold = await latchLandscapeHold(page, 120, 60);
      try {
        // The second tap is still down: the station has answered
        // transmit_on and reports the locked state, and the key reads
        // TX LOCK without moving.
        await page.waitForTimeout(secondHoldMs);
        await expect.poll(() => commands, { timeout: 5_000 }).toContain('transmit_on');
        await expect(page.locator('.m-ls-ptt'), `${label}: the locked key left the bar while the finger is down`).toHaveText(/TX LOCK/, { timeout: 5_000 });

        const lockedPtt = await boxOf(page, '.m-ls-ptt');
        const lockedUnkey = await boxOf(page, '.m-ls-unkey');
        expect(hold.heldPtt, `${label}: the PTT box moved between idle and held`).toEqual(idlePtt);
        expect(hold.heldUnkey, `${label}: the UNKEY box moved between idle and held`).toEqual(idleUnkey);
        expect(lockedPtt, `${label}: the PTT box moved between idle and locked`).toEqual(idlePtt);
        expect(lockedUnkey, `${label}: the UNKEY box moved between idle and locked`).toEqual(idleUnkey);
        expect(await fingerOnPtt(page, hold.x, hold.y), `${label}: the finger is over UNKEY at lift, not PTT`).toBe(true);

        await hold.cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
      } finally {
        await hold.cdp.detach();
      }
      await settle(page);

      expect(commands.filter((command) => command === 'transmit_on'), `${label}: expected exactly one transmit_on in [${commands.join(',')}]`).toHaveLength(1);
      expect(commands, `${label}: a force_off followed the lift in [${commands.join(',')}]`).not.toContain('force_off');
      expect(commands.intent()).toBe('transmit');
    });
  }
}

test('MOR-6429: one tap on TX LOCK ends the locked landscape transmission with exactly one force_off', async ({ page }) => {
  const commands = await prepare(page);
  await open(page, LANDSCAPE);
  const hold = await latchLandscapeHold(page, 120, 60);
  await page.waitForTimeout(170);
  await expect(page.locator('.m-ls-ptt')).toHaveText(/TX LOCK/, { timeout: 5_000 });
  await hold.cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  await hold.cdp.detach();
  await expect.poll(() => commands.intent()).toBe('transmit');

  const before = commands.filter((command) => command === 'force_off').length;
  await page.touchscreen.tap(hold.x, hold.y);
  await expect.poll(() => commands.filter((command) => command === 'force_off').length, { timeout: 3_000 }).toBe(before + 1);
  await expect.poll(() => commands.intent()).toBe('rx');
});

test('MOR-6429: one tap on UNKEY ends the locked landscape transmission with exactly one force_off', async ({ page }) => {
  const commands = await prepare(page);
  await open(page, LANDSCAPE);
  const hold = await latchLandscapeHold(page, 120, 60);
  await page.waitForTimeout(170);
  await expect(page.locator('.m-ls-ptt')).toHaveText(/TX LOCK/, { timeout: 5_000 });
  await hold.cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  await hold.cdp.detach();
  await expect.poll(() => commands.intent()).toBe('transmit');

  const unkey = await boxOf(page, '.m-ls-unkey');
  await page.touchscreen.tap(unkey.x + unkey.width / 2, unkey.y + unkey.height / 2);
  await expect.poll(() => commands.filter((command) => command === 'force_off').length, { timeout: 3_000 }).toBe(1);
  await expect.poll(() => commands.intent()).toBe('rx');
  expect(commands.filter((command) => command === 'transmit_on')).toHaveLength(1);
});

// MOR-6429, second step: every locked label fits the fixed 52×44 key
// without clipping. The fake server only yields the on-air claim while
// latched (TX LOCK, latched for real above); TX… LOCK and KEYING… are
// checked in the same box and locked styles by swapping the key's text,
// which is all the shared rule changes between the three.

// ── MOR-5766: the stop leaves on the finger's way down ──
// While a release is owed and the station reports transmit, UNKEY stands in
// PTT's place; when receive is reported, PTT comes back. If that happens
// between press and release, the page finds no click on UNKEY: the operator
// pressed UNKEY and no `force_off` left the page (6 of 8 tries with two late
// key commands on the stand). Finger down must already stop, so the swap
// under the finger cannot steal the stop.
test('MOR-5766: a stop owed on transmit survives the UNKEY/PTT swap under the finger', async ({ page }) => {
  const commands = await prepare(page, {
    initialReleaseOwed: { observedPtt: 'on' },
    reportRxAfterForceOff: true,
  });
  await open(page, PORTRAIT);

  const unkey = page.locator('[data-testid="ptt-fab-unkey"]');
  await expect(unkey).toBeVisible();
  await expect(page.locator('.ptt-fab')).toHaveCount(0);

  const box = await unkey.boundingBox();
  expect(box).not.toBeNull();
  const x = box!.x + box!.width / 2;
  const y = box!.y + box!.height / 2;
  const cdp = await page.context().newCDPSession(page);
  try {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
    // The stop is already on its way while the finger is still down. The
    // old markup sends nothing here: its stop travels on the click, and the
    // click belongs to the release — which lands on the PTT that the
    // station's receive swaps back under the finger, so the old page never
    // sends at all and this poll times out on it.
    await expect.poll(() => commands.filter((command) => command === 'force_off')).toHaveLength(1);
    // The station's receive arrives: PTT is back under the same finger.
    await expect(page.locator('.ptt-fab')).toBeVisible();
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  } finally {
    await cdp.detach();
  }
  await settle(page);
  // Exactly the one stop: the lift over the returned PTT must not key.
  expect(commands).toEqual(['force_off']);
});

test('MOR-5766: a press on the locked TX LOCK key stops once — the lift over the swapped-in UNKEY sends no second stop', async ({ page }) => {
  const commands = await prepare(page, {
    initialIntent: 'transmit',
    oweReleaseAfterForceOff: true,
  });
  await open(page, PORTRAIT);

  // The station reports the locked transmission: the FAB reads TX LOCK.
  await expect(page.locator('.ptt-fab')).toHaveText(/TX LOCK/, { timeout: 5_000 });

  const box = await boxOf(page, '.ptt-fab');
  const x = box.x + box.width / 2;
  const y = box.y + box.height / 2;
  const cdp = await page.context().newCDPSession(page);
  try {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
    // The stop leaves on the finger's way down, while it is still down.
    await expect.poll(() => commands.filter((command) => command === 'force_off')).toHaveLength(1);
    // The station still owes the release with the readback on TX: UNKEY
    // takes the FAB's place under the same finger.
    await expect(page.locator('[data-testid="ptt-fab-unkey"]')).toBeVisible({ timeout: 5_000 });
    await expect(page.locator('.ptt-fab')).toHaveCount(0);
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  } finally {
    await cdp.detach();
  }
  await settle(page);
  // Exactly the one stop: the lift's click lands on the swapped-in UNKEY,
  // which owns no press of its own, so it sends no second stop — and the
  // spent hold's own release sends nothing either.
  expect(commands).toEqual(['force_off']);
});

test('MOR-6429: the locked landscape key never clips TX LOCK, TX… LOCK or KEYING…', async ({ page }) => {
  const commands = await prepare(page);
  await open(page, LANDSCAPE);
  const hold = await latchLandscapeHold(page, 120, 60);
  await page.waitForTimeout(250);
  await expect(page.locator('.m-ls-ptt')).toHaveText(/TX LOCK/, { timeout: 5_000 });
  await hold.cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  await hold.cdp.detach();
  await expect.poll(() => commands.intent()).toBe('transmit');

  for (const label of ['TX LOCK', 'TX… LOCK', 'KEYING…']) {
    const box = await page.evaluate((text: string) => {
      const key = document.querySelector<HTMLElement>('.m-ls-ptt')!;
      key.textContent = text;
      void key.offsetWidth;
      return {
        scrollWidth: key.scrollWidth,
        clientWidth: key.clientWidth,
        scrollHeight: key.scrollHeight,
        clientHeight: key.clientHeight,
      };
    }, label);
    expect(box.scrollWidth, `${label} clips horizontally`).toBeLessThanOrEqual(box.clientWidth);
    expect(box.scrollHeight, `${label} clips vertically`).toBeLessThanOrEqual(box.clientHeight);
  }
});

// ── MOR-6431: nothing lies over anything in the landscape bar ──
// The centred TX badge lay over the CW and AM keys (932, 844) and the dBm
// reading (667); at 667 and 568 the frequency ran over LSB. Checks are soft
// and the picture is taken first, so a run on the old layout reports every
// overlap and still leaves its pictures.

interface BarPart { name: string; key: boolean; box: { x: number; y: number; width: number; height: number }; hit: boolean }

/** Every key and reading of the bar, the TX badge and the scope's transmit
 *  sentence: its box, and whether its centre and corners hit it. */
async function barParts(page: Page): Promise<BarPart[]> {
  return page.evaluate(() => {
    const bar = document.querySelector('.m-ls-bar')!;
    const describe = (el: Element, name: string, key: boolean) => {
      const r = el.getBoundingClientRect();
      const inset = 3;
      const points = [
        [r.x + r.width / 2, r.y + r.height / 2],
        [r.x + inset, r.y + inset], [r.right - inset, r.y + inset],
        [r.x + inset, r.bottom - inset], [r.right - inset, r.bottom - inset],
      ];
      return {
        name,
        key,
        box: { x: r.x, y: r.y, width: r.width, height: r.height },
        hit: points.every(([x, y]) => {
          const found = document.elementFromPoint(x, y);
          return found !== null && el.contains(found);
        }),
      };
    };
    const parts = [
      describe(bar.querySelector('.freq')!, 'the frequency', false),
      ...[...bar.querySelectorAll('button')].map((el, index) =>
        describe(el, `key ${index} "${(el.textContent ?? '').trim()}"`, true)),
      ...[...bar.querySelectorAll('.m-ls-smeter, .m-ls-dbm, .m-ls-filter')].map((el) =>
        describe(el, el.className.split(' ')[0], false)),
    ];
    const badge = document.querySelector('[data-testid="global-tx-indication"]');
    if (badge) parts.push(describe(badge, 'the TX badge', false));
    const sentence = document.querySelector('[data-testid="scope-tx-overlay"]');
    if (sentence) {
      const range = document.createRange();
      range.selectNodeContents(sentence);
      const r = range.getBoundingClientRect();
      parts.push({ name: 'the transmit sentence', key: false, hit: true,
        box: { x: r.x, y: r.y, width: r.width, height: r.height } });
    }
    return parts;
  });
}

for (const viewport of [LANDSCAPE, { width: 844, height: 390 }, LANDSCAPE_SMALL, { width: 568, height: 320 }]) {
  const size = `${viewport.width}x${viewport.height}`;
  test(`MOR-6431: landscape ${size}: the frequency, the TX badge and every key are clear of each other idle, transmitting and locked`, async ({ page }, testInfo) => {
    const commands = await prepare(page);
    await open(page, viewport);
    await page.evaluate(() => document.fonts.ready);
    const badge = page.getByTestId('global-tx-indication');

    const check = async (state: 'idle' | 'transmitting' | 'locked') => {
      const label = `${size}/${state}`;
      await page.screenshot({ path: testInfo.outputPath(`mor-6431-${size}-${state}.png`) });
      const parts = await barParts(page);
      expect(parts.filter((part) => part.key).length, `${label}: keys are missing`).toBe(9);
      expect(parts.some((part) => part.name === 'the TX badge'), `${label}: the TX badge`).toBe(state !== 'idle');
      const bar = await boxOf(page, '.m-ls-bar');
      for (const [index, part] of parts.entries()) {
        const { box } = part;
        expect.soft(box.x >= -0.5 && box.y >= -0.5
          && box.x + box.width <= viewport.width + 0.5 && box.y + box.height <= viewport.height + 0.5,
        `${label}: ${part.name} is not fully on the screen`).toBe(true);
        if (part.key) expect.soft(part.hit, `${label}: ${part.name} is not under the finger`).toBe(true);
        if (part.name === 'the transmit sentence') {
          expect.soft(box.y, `${label}: the bar covers the transmit sentence`)
            .toBeGreaterThanOrEqual(bar.y + bar.height - 0.5);
        }
        for (const other of parts.slice(index + 1)) {
          const apart = box.x + box.width <= other.box.x + 0.5 || other.box.x + other.box.width <= box.x + 0.5
            || box.y + box.height <= other.box.y + 0.5 || other.box.y + other.box.height <= box.y + 0.5;
          expect.soft(apart, `${label}: ${part.name} and ${other.name} overlap`).toBe(true);
        }
      }
      // PTT and UNKEY keep the top right corner whatever the readings do.
      expect.soft(await boxOf(page, '.m-ls-ptt'), `${label}: PTT left its place`)
        .toEqual({ x: viewport.width - 60, y: 4, width: 52, height: 44 });
      // One row where everything fits: the bar is what it was.
      if (viewport.width >= 844) expect.soft(bar.height, `${label}: the bar grew`).toBe(52);
    };

    await check('idle');

    const finger = await Finger.down(page, page.locator('.m-ls-ptt'));
    await expect(badge).toHaveAttribute('data-tx', 'on', { timeout: 5_000 });
    await expectRenderedHeld(page, true);
    await expect(page.getByTestId('scope-tx-overlay')).toBeVisible();
    await check('transmitting');
    await finger.lift();
    await expect.poll(() => commands.intent()).toBe('rx');
    await expect(badge).toHaveCount(0);
    await settle(page);

    const hold = await latchLandscapeHold(page, 120, 60);
    await page.waitForTimeout(170);
    await expect(page.locator('.m-ls-ptt')).toHaveText(/TX LOCK/, { timeout: 5_000 });
    await hold.cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await hold.cdp.detach();
    await expect(badge).toHaveAttribute('data-tx', 'on', { timeout: 5_000 });
    await check('locked');
  });
}

// Green on the old layout too: there the badge is painted over these points
// but is `pointer-events: none`. It answers the ticket's open question.
test('MOR-6431: a tap on the upper edge of CW and AM reaches the key while transmitting', async ({ page }) => {
  await prepare(page, { initialIntent: 'transmit' });
  await open(page, LANDSCAPE);
  await expect(page.getByTestId('global-tx-indication')).toBeVisible();
  await page.evaluate(() => {
    const seen: string[] = [];
    Object.assign(window, { __tapped: seen });
    document.addEventListener('pointerdown', (event) => {
      const key = event.target instanceof Element ? event.target.closest('button') : null;
      if (event.isTrusted) seen.push(key?.textContent?.trim() ?? 'no key');
    }, true);
  });
  for (const mode of ['CW', 'AM']) {
    const box = (await page.locator('.m-ls-mode-btn', { hasText: mode }).boundingBox())!;
    await page.touchscreen.tap(box.x + box.width / 2, box.y + 6);
  }
  expect(await page.evaluate(() => (window as Window & { __tapped?: string[] }).__tapped)).toEqual(['CW', 'AM']);
});

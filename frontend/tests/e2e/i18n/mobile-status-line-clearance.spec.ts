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
 */

import { expect, test, type Page } from '@playwright/test';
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
  // visible only after its 1 s delayed appearance; nothing moves.
  prepared.sendControl(RECOVERING_EVENT);
  const restoring = page.getByTestId('rx-audio-restoring');
  await expect(restoring).toBeAttached();
  expect(await restoring.isVisible(), 'restoring line visible before its 1 s delay').toBe(false);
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
  // directly under the bar, never on top of a key.
  prepared.sendControl(RECOVERING_EVENT);
  const restoring = page.getByTestId('rx-audio-restoring');
  await expect(restoring).toBeAttached();
  expect(await restoring.isVisible(), 'restoring line visible before its 1 s delay').toBe(false);
  await expect(restoring, 'restoring line never appeared').toBeVisible({ timeout: 5_000 });
  expectBoxesUnmoved(baseline, await measureKeys(page, LANDSCAPE_KEYS), 'landscape/restoring');
  const restoringBox = (await restoring.boundingBox())!;
  const bar = await barBox();
  expect(restoringBox.y, 'landscape: restoring line overlaps the bar')
    .toBeGreaterThanOrEqual(bar.y + bar.height - 0.5);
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
  const retriesBefore = prepared.commands.filter((name) => name === 'audio_retry').length;
  await failure.getByRole('button').click();
  await expect.poll(() => prepared.commands.filter((name) => name === 'audio_retry').length)
    .toBe(retriesBefore + 1);
  await expect(failure.getByText(/Audio retry is not available/)).toBeVisible();
  expectBoxesUnmoved(baseline, await measureKeys(page, LANDSCAPE_KEYS), 'landscape/failure-refusal');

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
});

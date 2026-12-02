// THROWAWAY — before/after screenshots for PR #4839 (blur removal over the
// panorama). Untracked, never committed. Runs under playwright.i18n.config.ts
// (built dist served by vite preview, HTTP/WS stubbed at the page boundary).
//
//   SHOTS_OUT=<absolute dir> SHOTS_TAG=after|before \
//   npx playwright test -c ./playwright.i18n.config.ts zz-shots-4839
//
// Scope data: the recorded IC-705 live-air 20 m wave
// (tests/fixtures/scope-wire/ic705_air_20m_ref+10.frames, 83 frames, view
// 14,272,000–14,372,000 Hz, width 475) replayed over the mocked /api/v1/scope
// socket in a loop with a running `seq` (the waterfall dedupes frames by
// (epoch, seq), MOR-4383, so a replayed seq draws no new row). The stream is
// periodic and every capture is taken at the same loop boundary, so BEFORE and
// AFTER show the same pixels.
import { test, expect, type Page, type WebSocketRoute } from '@playwright/test';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import {
  fulfillControllerRoute, mockCapabilities, mockControllerHeartbeatAck, mockInfo,
  mockLocalControllerStatus, mockState,
} from './fixtures';
import type { Capabilities } from '../../../src/lib/types/capabilities';
import type { ServerState } from '../../../src/lib/types/state';

const OUT = process.env.SHOTS_OUT;
const TAG = process.env.SHOTS_TAG ?? 'after';
const FRAME_INTERVAL_MS = Number(process.env.SHOTS_FRAME_INTERVAL_MS ?? 50);
const PREROLL_LOOPS = Number(process.env.SHOTS_PREROLL_LOOPS ?? 4);
if (!OUT) throw new Error('SHOTS_OUT (absolute directory for the PNGs) is required');
mkdirSync(OUT, { recursive: true });

// The waterfall is WebGL2. Headless Chromium on the Mac mini has no GPU-backed
// WebGL2, so request the same software rasteriser playwright.journey.config.ts
// uses (MOR-4450); without it the panel shows "WebGL required for the waterfall".
test.use({ launchOptions: { args: ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'] } });

// ── Radio state: the PR's own i18n row (mobile-operator-recovery.spec.ts) ──
function observedLeaf(leaf: string) {
  return {
    storePath: `main.${leaf}`, observed: true,
    freshness: 'fresh' as const, availability: 'available' as const,
    lastObservedMonotonic: 0,
  };
}
const { sub: _unusedSub, ...singleReceiverState } = mockState;
// VFO parked on the recorded wave's centre: the client's default 100 kHz
// follow view then IS the frames' 14,272,000–14,372,000 Hz view.
const VFO_HZ = 14_322_000;
const state = {
  ...singleReceiverState,
  main: {
    ...mockState.main, freqHz: VFO_HZ, mode: 'USB', filter: 3, filterWidth: 2400,
    unselectedVfo: { freqHz: 14_074_000, mode: 'LSB', filterNum: 1, dataMode: 0 },
  },
  fieldStatus: {
    'main.filterWidth': observedLeaf('filterWidth'),
    'main.agc': observedLeaf('agc'),
    'main.nb': observedLeaf('nb'),
    'main.nr': observedLeaf('nr'),
  },
} satisfies Omit<ServerState, 'sub'>;
const capabilities = {
  ...mockCapabilities, model: 'IC-7300', receivers: 1,
  vfoScheme: 'ab', vfoReadback: 'selected_unselected', audioTx: true, audioTxRoute: 'usb',
  audioTxRequiredModInputSource: null,
  capabilities: ['scope', 'audio', 'tx', 'filter_width', 'agc', 'nb', 'nr'],
} satisfies Capabilities;
const managedTransmit = {
  schemaVersion: 1, sampledAt: '2026-09-05T02:00:21.182Z',
  managedTransmit: { status: 'available', intent: { kind: 'rx' }, releaseRequired: false,
    lastError: null, lastActuation: null, abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null } },
  txObservation: { observedPtt: 'off' },
};

// ── Recorded scope wave ──
const FRAMES: Buffer[] = (() => {
  const bytes = readFileSync(resolve(process.cwd(), '../tests/fixtures/scope-wire/ic705_air_20m_ref+10.frames'));
  const frames: Buffer[] = [];
  let offset = 0;
  while (offset < bytes.length) {
    const length = bytes.readUInt32LE(offset);
    offset += 4;
    frames.push(bytes.subarray(offset, offset + length));
    offset += length;
  }
  return frames;
})();
const FIRST_SEQ = FRAMES[0].readUInt32LE(12);
const header = (frame: Buffer) => {
  const identityLength = frame.readUInt8(3);
  return {
    sourceId: frame.subarray(56, 56 + identityLength).toString('latin1'),
    receiver: frame.readUInt16LE(4),
    width: frame.readUInt16LE(6),
    startHz: frame.readDoubleLE(24), endHz: frame.readDoubleLE(32),
    coverageStartHz: frame.readDoubleLE(40), coverageEndHz: frame.readDoubleLE(48),
  };
};
/** The recorded pixels under a fresh wire sequence number (u32 LE at byte 12). */
function withSequence(frame: Buffer, seq: number): Buffer {
  const copy = Buffer.from(frame);
  copy.writeUInt32LE(seq >>> 0, 12);
  return copy;
}
// Ping-pong cycle (forward, then back) so the replay has no seam at the wrap
// and the waterfall repeats with double the recording's length.
const CYCLE: Buffer[] = [...FRAMES, ...FRAMES.slice(1, -1).reverse()];

// ── EiBi database stand-in (deterministic) ──
const LANGUAGES = ['English', 'German', 'French', 'Spanish', 'Russian', 'Portuguese', 'Arabic', 'Chinese', 'Japanese', 'Korean', 'Turkish', 'Italian', 'Hindi', 'Persian', 'Dutch', 'Polish', 'Romanian', 'Vietnamese', 'Thai', 'Indonesian', 'Swahili', 'Amharic', 'Greek', 'Ukrainian'];
const COUNTRIES = ['Romania', 'Turkey', 'China', 'Vietnam', 'Egypt', 'Cuba', 'Albania', 'India', 'Iran', 'South Korea', 'Japan', 'Russia', 'Spain', 'Algeria', 'Ethiopia', 'Saudi Arabia', 'Taiwan', 'Poland', 'Germany', 'France', 'Portugal', 'Nigeria', 'Thailand', 'Indonesia'];
const BROADCASTERS = ['Radio Romania International', 'Voice of Turkey', 'China Radio International', 'Voice of Vietnam', 'Radio Cairo', 'Radio Habana Cuba', 'Radio Tirana', 'All India Radio', 'IRIB World Service', 'KBS World Radio', 'Radio Japan', 'Radio Rossii', 'Radio Exterior de España', 'Radio Algérienne', 'Radio Ethiopia', 'Saudi Radio', 'Radio Taiwan International', 'Radio Poland', 'Deutsche Welle', 'Radio France Internationale', 'RDP Internacional', 'Voice of Nigeria', 'Radio Thailand', 'Voice of Indonesia'];
const SITES = ['Tiganesti', 'Emirler', 'Kashgar', 'Son Tay', 'Abis', 'Bauta', 'Saranda', 'Bengaluru', 'Sirjan', 'Kimjae', 'Yamata', 'Taldom', 'Noblejas', 'Bechar', 'Gedea', 'Riyadh', 'Tamsui', 'Solec', 'Moosbrunn', 'Issoudun', 'Mundriliba', 'Kigali', 'Udon Thani', 'Palembang'];
const TARGETS = ['Europe', 'North America', 'South America', 'East Asia', 'South Asia', 'Middle East', 'Africa', 'Pacific', 'Central America'];
const BANDS: Array<[string, number, number]> = [
  ['120m', 2300, 2495], ['90m', 3200, 3400], ['75m', 3900, 4000], ['60m', 4750, 5060], ['49m', 5900, 6200],
  ['41m', 7200, 7450], ['31m', 9400, 9900], ['25m', 11600, 12100], ['22m', 13570, 13870], ['19m', 15100, 15830],
  ['16m', 17480, 17900], ['13m', 21450, 21850], ['11m', 25670, 26100],
];
const STATIONS = (() => {
  const list = [];
  for (let i = 0; i < 48; i++) {
    const [band, lo, hi] = BANDS[(i * 5) % BANDS.length];
    const slots = Math.floor((hi - lo) / 5);
    const hour = (i * 3) % 23;
    const language = LANGUAGES[(i * 7) % LANGUAGES.length];
    list.push({
      freq_khz: lo + ((i * 7919) % slots) * 5,
      station: BROADCASTERS[(i * 11) % BROADCASTERS.length],
      language_name: language, language: language.slice(0, 3).toLowerCase(),
      time_str: `${String(hour).padStart(2, '0')}00-${String(hour + 1).padStart(2, '0')}30`,
      days: ['Daily', 'Mon-Sat', 'Sun-Fri'][i % 3],
      target: TARGETS[(i * 13) % TARGETS.length],
      country: COUNTRIES[(i * 17) % COUNTRIES.length],
      band, on_air: true, remarks: SITES[(i * 19) % SITES.length],
    });
  }
  return list.sort((a, b) => a.freq_khz - b.freq_khz);
})();
const eibiStatus = {
  loaded: true, last_updated: '2026-11-09T20:40:00Z', season: 'b26',
  languages: LANGUAGES, countries: COUNTRIES,
};
const eibiBands = BANDS.map(([band]) => ({
  band, total: STATIONS.filter((s) => s.band === band).length,
  on_air: STATIONS.filter((s) => s.band === band && s.on_air).length,
}));

// ── Page-boundary backend ──
interface Scope {
  socket: WebSocketRoute | null;
  subscribed: boolean;
  subscribes: unknown[];
  index: number;
  sent: number;
  streaming: boolean;
}

const heartbeats = new Set<ReturnType<typeof setInterval>>();

async function prepare(page: Page): Promise<Scope> {
  const scope: Scope = { socket: null, subscribed: false, subscribes: [], index: 0, sent: 0, streaming: false };
  await page.addInitScript(() => {
    // Production-default workspace (layout auto, default theme): no override.
    localStorage.removeItem('rigplane:workspace');
    localStorage.setItem('rigplane.i18n.locale', 'en-US');
  });
  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (request.method() !== 'GET') {
      if (pathname === '/api/v1/controller') return fulfillControllerRoute(route);
      await route.fulfill({ status: 404, body: '{}' });
      return;
    }
    if (pathname === '/api/v1/band-plan/layers') {
      return route.fulfill({ json: {
        layers: [{ layer: 'amateur', name: 'Amateur' }, { layer: 'broadcast', name: 'Broadcast' }],
      } });
    }
    if (pathname === '/api/v1/eibi/status') return route.fulfill({ json: eibiStatus });
    if (pathname === '/api/v1/eibi/bands') return route.fulfill({ json: { bands: eibiBands } });
    if (pathname === '/api/v1/eibi/stations') {
      return route.fulfill({ json: { stations: STATIONS, total: STATIONS.length, pages: 1 } });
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
  await page.routeWebSocket(/.*/, (socket) => {
    const pathname = new URL(socket.url()).pathname;
    if (pathname === '/api/v1/scope') {
      scope.socket = socket;
      const first = header(FRAMES[0]);
      socket.onMessage((message) => {
        const frame = JSON.parse(String(message));
        if (frame.type !== 'subscribe') return;
        scope.subscribed = true;
        scope.subscribes.push(frame);
        // The grant the real handler sends for a settled follow request.
        socket.send(JSON.stringify({
          type: 'granted', sourceId: first.sourceId, receiver: first.receiver,
          view: { startHz: first.startHz, endHz: first.endHz },
          coverage: { startHz: first.coverageStartHz, endHz: first.coverageEndHz },
          width: first.width, fps: 20,
          ...(Number.isSafeInteger(frame.requestSeq)
            ? { requestSeq: frame.requestSeq, requestState: 'settled' } : {}),
        }));
      });
      return;
    }
    socket.onMessage((message) => {
      const frame = JSON.parse(String(message));
      if (frame.type === 'controller_heartbeat') {
        socket.send(JSON.stringify(mockControllerHeartbeatAck));
      }
    });
    if (pathname === '/api/v1/ws') {
      // The status bar calls the link stale 5 s after the last committed state
      // update, and the client only commits an ADVANCING state
      // (live-metadata.ts isStateAdvance): the real radio's periodic freshness
      // broadcasts advance freshnessRevision/observationSeq while the radio
      // values stand still, so that is what this replays.
      let tick = 0;
      const stateUpdate = () => JSON.stringify({ type: 'state_update', data: {
        ...state, freshnessRevision: state.freshnessRevision + tick,
        observationSeq: state.observationSeq + tick, type: 'full',
        data: { ...state, freshnessRevision: state.freshnessRevision + tick, observationSeq: state.observationSeq + tick },
      } });
      socket.send(stateUpdate());
      const heartbeat = setInterval(() => { tick += 1; socket.send(stateUpdate()); }, 2000);
      heartbeats.add(heartbeat);
      socket.onClose?.(() => clearInterval(heartbeat));
    }
  });
  return scope;
}

test.afterEach(() => {
  for (const heartbeat of heartbeats) clearInterval(heartbeat);
  heartbeats.clear();
});

async function settled(page: Page) {
  await expect(page.locator('.m-layout, .m-landscape, .radio-layout')).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
}

/** Resolves after two animation frames: the frame sent before it has been delivered and drawn. */
function rendered(page: Page): Promise<void> {
  return page.evaluate(() => new Promise<void>((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));
}

/**
 * Stream the periodic recording until stopped; stop() parks on a cycle
 * boundary. One frame per two animation frames: the panel delivers frames
 * coalesced per animation frame, so a fixed-time cadence can drop a row here
 * and there and the two sides would show the waterfall a row apart.
 */
async function startStream(page: Page, scope: Scope): Promise<void> {
  expect(scope.socket, 'scope socket connected').not.toBeNull();
  // Frames that arrive before the panel attached its sink are dropped; a
  // dropped first frame would phase-shift the whole replay.
  await page.waitForTimeout(1000);
  scope.streaming = true;
  void (async () => {
    while (scope.streaming) {
      scope.socket!.send(withSequence(CYCLE[scope.index], FIRST_SEQ + scope.sent));
      scope.index = (scope.index + 1) % CYCLE.length;
      scope.sent += 1;
      await rendered(page);
    }
  })();
}
async function stopAtBoundary(page: Page, scope: Scope): Promise<void> {
  while (scope.index !== 0) await page.waitForTimeout(5);
  scope.streaming = false;
  await rendered(page);
}

async function openEiBi(page: Page, label: string): Promise<void> {
  await page.getByTestId('scope-more').first().click();
  const stations = page.getByRole('button', { name: 'EiBi Stations', exact: true }).first();
  await expect(stations).toBeVisible();
  const box = await stations.boundingBox();
  const cover = box ? await page.evaluate(({ x, y }) => {
    const element = document.elementFromPoint(x, y);
    return element ? `${element.tagName}.${element.className}`.slice(0, 200) : null;
  }, { x: box.x + box.width / 2, y: box.y + box.height / 2 }) : null;
  console.log(`[shots-4839] ${label}: EiBi button box ${JSON.stringify(box)}, element at its centre: ${cover}`);
  if (process.env.SHOTS_DEBUG) {
    await page.screenshot({ path: resolve(OUT!, `debug-more-panel-${TAG}-${label}.png`) });
  }
  // A covered button cannot take a pointer click; keyboard activation reaches it.
  if (cover && !/\beibi-key\b/.test(cover)) {
    console.log(`[shots-4839] ${label}: pointer click intercepted, activating with the keyboard`);
    await stations.focus();
    await page.keyboard.press('Enter');
  } else {
    await stations.click();
  }
  const backdrop = page.locator('.eibi-backdrop');
  await expect(backdrop).toBeVisible();
  await expect(page.locator('.eibi-table tbody tr.station-row')).toHaveCount(STATIONS.length);
}

async function capture(page: Page, scope: Scope, name: string, selectors: string[]): Promise<void> {
  await page.mouse.move(1, 1);
  await stopAtBoundary(page, scope);
  const path = resolve(OUT!, `${name}-${TAG}.png`);
  const started = Date.now();
  await page.screenshot({ path, animations: 'disabled' });
  const screenshotMs = Date.now() - started;
  const meta = await page.evaluate((sels) => ({
    viewport: { width: innerWidth, height: innerHeight, dpr: devicePixelRatio },
    hidden: document.hidden,
    hatches: document.querySelectorAll('.scope-hatch').length,
    effects: sels.map((selector) => ({
      selector, count: document.querySelectorAll(selector).length,
      backdrop: [...document.querySelectorAll(selector)].map((element) => getComputedStyle(element).getPropertyValue('backdrop-filter')),
    })),
  }), selectors);
  writeFileSync(resolve(OUT!, `meta-${TAG}-${name}.json`), JSON.stringify({ ...meta, screenshotMs, framesSent: scope.sent }, null, 2));
  test.info().annotations.push({ type: 'capture', description: `${path} (${screenshotMs} ms, frames sent ${scope.sent})` });
}

const DESKTOP_VIEWPORT = (() => {
  const match = /^(\d+)x(\d+)$/.exec(process.env.SHOTS_DESKTOP_VIEWPORT ?? '1920x1080');
  if (!match) throw new Error('SHOTS_DESKTOP_VIEWPORT must be WxH');
  return { width: Number(match[1]), height: Number(match[2]) };
})();

test.describe(`desktop ${DESKTOP_VIEWPORT.width}x${DESKTOP_VIEWPORT.height}`, () => {
  test.use({ viewport: DESKTOP_VIEWPORT, isMobile: false, hasTouch: false, deviceScaleFactor: 1 });
  test('desktop-eibi', async ({ page }) => {
    test.setTimeout(360_000);
    const scope = await prepare(page);
    await page.goto('/');
    await settled(page);
    await expect(page.locator('.radio-layout')).toBeVisible();
    await expect.poll(() => scope.subscribed, { timeout: 15_000 }).toBe(true);
    startStream(page, scope);
    // Several cycles fill the waterfall (one row group per new frame) and
    // converge the trace ballistics onto the periodic replay.
    await expect.poll(() => scope.sent, { timeout: 240_000 }).toBeGreaterThanOrEqual(CYCLE.length * PREROLL_LOOPS);
    await openEiBi(page, `${DESKTOP_VIEWPORT.width}x${DESKTOP_VIEWPORT.height}`);
    await page.locator('.eibi-table tbody tr.station-row').first().waitFor();
    await capture(page, scope, 'desktop-eibi', ['.eibi-backdrop']);
  });
});

test.describe('phone landscape 844x390', () => {
  test.use({ viewport: { width: 844, height: 390 }, isMobile: true, hasTouch: true, deviceScaleFactor: 2 });
  test('mobile-ls-overlay', async ({ page }) => {
    test.setTimeout(360_000);
    const scope = await prepare(page);
    await page.goto('/');
    await settled(page);
    const overlay = page.locator('.m-ls-overlay');
    await expect(overlay).toBeVisible();
    await expect(page.locator('.spectrum-panel')).toBeVisible();
    await expect.poll(() => scope.subscribed, { timeout: 15_000 }).toBe(true);
    startStream(page, scope);
    await expect.poll(() => scope.sent, { timeout: 240_000 }).toBeGreaterThanOrEqual(CYCLE.length * PREROLL_LOOPS);
    await capture(page, scope, 'mobile', ['.m-ls-overlay']);
  });
});

// No portrait row on purpose: the portrait phone keeps the scope controls in
// the SCOPE chip tab (MOR-2851) and its "More" sheet carries the radio's scope
// settings only — the Layers/EiBi entry of the desktop More panel is not
// rendered there, so the EiBi browser is unreachable in the phone layouts.
// The mobile overlay this PR touches is the landscape bar (.m-ls-overlay).

// ── THROWAWAY addition (2026-12-02): phone PORTRAIT 390x844, dSF 2, mobile UA, touch ──
// iPhone 13 descriptor = viewport 390x844, isMobile, hasTouch, mobile Safari UA;
// only deviceScaleFactor is overridden (3 -> 2). Selected with `-g portrait`.
import { devices } from '@playwright/test';
const PORTRAIT_PHONE = { ...devices['iPhone 13'], deviceScaleFactor: 2 };
test.describe('phone portrait 390x844', () => {
  test.use(PORTRAIT_PHONE);
  for (const [theme, label] of [['', 'dark'], ['github-light', 'light']] as const) {
    test(`mobile-portrait-${label}`, async ({ page }) => {
      test.setTimeout(360_000);
      const scope = await prepare(page);
      // Registered after prepare()'s init script, so it runs after it and wins.
      await page.addInitScript((t) => {
        if (t) localStorage.setItem('rigplane:workspace', JSON.stringify({ version: 2, theme: t }));
      }, theme);
      await page.goto('/');
      await settled(page);
      await expect(page.locator('.spectrum-panel')).toBeVisible();
      await expect.poll(() => scope.subscribed, { timeout: 15_000 }).toBe(true);
      startStream(page, scope);
      await expect.poll(() => scope.sent, { timeout: 240_000 }).toBeGreaterThanOrEqual(CYCLE.length * PREROLL_LOOPS);
      await page.mouse.move(1, 1);
      await stopAtBoundary(page, scope);
      const path = resolve(OUT!, `mobile-portrait-390x844-${TAG}-${label}.png`);
      await page.screenshot({ path, animations: 'disabled' });
      const meta = await page.evaluate(() => {
        const panel = document.querySelector('.spectrum-panel');
        const r = panel ? panel.getBoundingClientRect() : null;
        return {
          viewport: { width: innerWidth, height: innerHeight, dpr: devicePixelRatio },
          ua: navigator.userAgent, maxTouchPoints: navigator.maxTouchPoints,
          theme: document.documentElement.dataset.theme ?? null,
          spectrum: r ? { x: r.x, y: r.y, w: r.width, h: r.height } : null,
          scroll: { x: scrollX, y: scrollY },
        };
      });
      writeFileSync(resolve(OUT!, `meta-${TAG}-mobile-portrait-${label}.json`), JSON.stringify({ ...meta, framesSent: scope.sent }, null, 2));
      console.log(`[shots-4839] portrait ${TAG} ${label}: ${JSON.stringify(meta)}`);
    });
  }
});

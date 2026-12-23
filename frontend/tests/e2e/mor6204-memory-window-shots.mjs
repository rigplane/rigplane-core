/**
 * MOR-6204: pictures of the REAL built web UI's new Memory window, served by
 * the repo's own fake radio (tests/e2e/memory_journey_web_server.py,
 * --model IC-705; never a real radio). `/api/v1/memories` is intercepted
 * with invented pages built from src/lib/types/memory-list.ts: three groups,
 * names, tones, shifts, one `unreadable` slot. Russian UI; the window
 * carries no write controls in this release (list, names, search, Recall
 * only).
 *
 * Run on the test machine from frontend/ (build first: npm run build):
 *   node tests/e2e/mor6204-memory-window-shots.mjs /tmp/mor6204-shots
 */
import { chromium } from '@playwright/test';
import { spawn } from 'node:child_process';
import { mkdirSync } from 'node:fs';
import path from 'node:path';

const outDir = process.argv[2] ?? '/tmp/mor6204-shots';
mkdirSync(outDir, { recursive: true });

const frontendDir = path.resolve(new URL('../..', import.meta.url).pathname);
const repoRoot = path.resolve(frontendDir, '..');
const PORT = 18893;
const BASE = `http://127.0.0.1:${PORT}`;

/* ── The invented book (MemoryPageDto, lib/types/memory-list.ts) ── */
const FIELDS = ['name', 'frequency', 'mode', 'toneMode', 'tone', 'duplex', 'offset'];
const GROUPS = { first: 0, last: 2 };
const CHANNELS = { first: 0, last: 29 };
const STORED = {
  '0/0': { name: 'NORTH RP', frequencyHz: 145_225_000, mode: 'FM', toneMode: 'tone', toneCentiHz: 10_000, duplex: 'minus', offsetHz: 600_000 },
  '0/3': { name: 'CLUB 2M', frequencyHz: 145_500_000, mode: 'FM' },
  '0/7': { name: 'SIMPLEX', frequencyHz: 145_575_000, mode: 'FM', duplex: 'simplex' },
  '1/1': { name: 'HILLTOP', frequencyHz: 433_050_000, mode: 'FM', toneMode: 'tsql', tsqlCentiHz: 8_850, duplex: 'plus', offsetHz: 1_600_000 },
  '1/9': { name: 'EAST RP', frequencyHz: 434_600_000, mode: 'FM', toneMode: 'tone', toneCentiHz: 12_350, duplex: 'minus', offsetHz: 1_600_000 },
  '2/2': { name: 'CW CALL', frequencyHz: 14_070_000, mode: 'CW' },
  '2/5': { name: 'FT8', frequencyHz: 14_074_000, mode: 'USB', dataMode: true },
  '2/11': { name: 'CLUB HF', frequencyHz: 7_100_000, mode: 'LSB' },
};
const UNREADABLE = '1/7';

function inventedPage(url) {
  const group = Number(url.searchParams.get('group') ?? GROUPS.first);
  const start = Number(url.searchParams.get('start') ?? CHANNELS.first);
  const count = Number(url.searchParams.get('count') ?? 25);
  const entries = [];
  for (let channel = start; channel <= Math.min(start + count - 1, CHANNELS.last); channel += 1) {
    const key = `${group}/${channel}`;
    if (key === UNREADABLE) entries.push({ group, channel, empty: false, status: 'unreadable' });
    else if (STORED[key]) entries.push({ group, channel, empty: false, status: 'stored', ...STORED[key] });
    else entries.push({ group, channel, empty: true, status: 'empty' });
  }
  return {
    addressing: 'group_channel', group, groups: GROUPS, channels: CHANNELS,
    recall: true, fields: FIELDS, entries,
  };
}

/* ── The fake-radio server (repo's own journey server) ── */
function startServer() {
  const child = spawn('uv', ['run', 'python', 'tests/e2e/memory_journey_web_server.py',
    '--port', String(PORT), '--model', 'IC-705'], { cwd: repoRoot, stdio: ['ignore', 'pipe', 'pipe'] });
  child.stderr.on('data', (chunk) => process.stderr.write(`[server] ${chunk}`));
  return child;
}

async function waitForServer(timeoutMs = 60_000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    try {
      const reply = await fetch(`${BASE}/api/v1/state`);
      if (reply.ok) return;
    } catch { /* not up yet */ }
    if (Date.now() > deadline) throw new Error('the fake-radio server did not come up');
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
}

/* ── One pictured page: Russian locale, optional light theme ── */
async function picturedPage(browser, { viewport, theme = null }) {
  const context = await browser.newContext({ viewport, locale: 'ru-RU' });
  await context.addInitScript((wsTheme) => {
    localStorage.setItem('rigplane.i18n.locale', 'ru-RU');
    if (wsTheme) localStorage.setItem('rigplane:workspace', JSON.stringify({ version: 2, theme: wsTheme }));
  }, theme);
  const page = await context.newPage();
  await page.route('**/api/v1/memories**', (route) => {
    route.fulfill({
      status: 200, contentType: 'application/json',
      body: JSON.stringify(inventedPage(new URL(route.request().url()))),
    });
  });
  await page.goto(`${BASE}/?ui=v2`, { waitUntil: 'domcontentloaded' });
  return { context, page };
}

async function shoot(page, name) {
  const file = path.join(outDir, name);
  await page.screenshot({ path: file });
  console.log(`shot: ${file}`);
}

/** Wait until the open window has read the whole invented book. */
async function bookRead(page) {
  await page.getByTestId('mw-row-radio/1/7').waitFor({ state: 'visible', timeout: 15_000 }); // the unreadable slot
  await page.getByTestId('mw-row-radio/2/11').waitFor({ state: 'visible', timeout: 15_000 }); // the last group's row
}

const server = startServer();
try {
  await waitForServer();
  const browser = await chromium.launch({
    args: ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'], // the mini has no GPU WebGL2 (MOR-4450)
  });
  try {
    // 1. Desktop main screen (what opens the window) + the window, dark.
    {
      const { context, page } = await picturedPage(browser, { viewport: { width: 1200, height: 900 } });
      await page.getByTestId('memory-open').waitFor({ state: 'visible', timeout: 15_000 });
      // The button lives in the sidebar's scroll area: bring it on screen so
      // the main screen shows what opens the window.
      await page.getByTestId('memory-open').scrollIntoViewIfNeeded();
      await shoot(page, 'main-desktop-1200x900-dark.png');
      await page.getByTestId('memory-open').click();
      await bookRead(page);
      await shoot(page, 'memory-window-1200x900-dark.png');
      await context.close();
    }
    // 2. The window at 1200x900, light theme.
    {
      const { context, page } = await picturedPage(browser, { viewport: { width: 1200, height: 900 }, theme: 'solarized-light' });
      await page.getByTestId('memory-open').click();
      await bookRead(page);
      await shoot(page, 'memory-window-1200x900-light.png');
      await context.close();
    }
    // 3. The window at 1100x800, dark.
    {
      const { context, page } = await picturedPage(browser, { viewport: { width: 1100, height: 800 } });
      await page.getByTestId('memory-open').click();
      await bookRead(page);
      await shoot(page, 'memory-window-1100x800-dark.png');
      await context.close();
    }
    // 4. Phone: the main screen's MEMORY chip, then the window at 375x812.
    {
      const { context, page } = await picturedPage(browser, { viewport: { width: 375, height: 812 } });
      const chip = page.locator('button[aria-controls="m-chip-panel-memory"]');
      await chip.waitFor({ state: 'visible', timeout: 15_000 });
      await chip.scrollIntoViewIfNeeded();
      await shoot(page, 'main-phone-375x812-dark.png');
      await chip.click();
      const open = page.locator('#m-chip-panel-memory').getByTestId('memory-open');
      await open.waitFor({ state: 'visible', timeout: 15_000 });
      await open.click();
      await bookRead(page);
      await shoot(page, 'memory-window-375x812-dark.png');
      await context.close();
    }
  } finally {
    await browser.close();
  }
} finally {
  server.kill('SIGTERM'); // our own process, by handle
}

import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { availableParallelism, loadavg } from 'node:os';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { journeyPort, startJourneyServer, type JourneyServerHandle } from './server-process';

/**
 * MOR-6205: Store/Clear in the NEW memory window, end to end through the
 * real WebServer into a simulator radio — the window's own buttons and
 * dialogs -> panel-commands (`requestRadioStore` / `requestRadioClear`) ->
 * WebSocket (one addressed `memory_write` carrying the chosen group and
 * channel, grouped `memory_clear`) -> server handler
 * (src/rigplane/web/handlers/control.py: `_enqueue_rc_memory`) -> command
 * queue drain -> the fake's MemoryCapable surface, then the
 * `GET /api/v1/memories` read-back. Every radio here is simulated
 * (tests/e2e/memory_journey_web_server.py, MemoryJourneyRadio); nothing in
 * this spec can touch hardware. The fake stands in for the real Icom
 * backend's memory surface (src/rigplane/runtime/radio.py IcomRadio:
 * `memory_write` / `memory_clear` / `read_memory_entries` — CI-V 0x09
 * write-VFO-to-memory, the profile-declared clear and the 1A 00 channel
 * read).
 *
 * Behaviour this spec owns (all simulated):
 *
 * - Store on a readable radio (IC-705, the table): the Store dialog lists
 *   the chosen group's channels with honest labels (stored shows its
 *   frequency, Empty says Empty, Unreadable says Unreadable — never "free"),
 *   suggests a genuinely empty channel, probes the chosen channel and asks
 *   once before overwriting a stored or an unreadable slot, stores into an
 *   empty slot without a question, sends ONE addressed `memory_write` with
 *   the chosen group and channel (the VFO never moves), and reports the
 *   listing read-back plainly (Stored / mismatch / could not be read back).
 * - Clear on a readable radio: the row's own Clear button asks once, sends
 *   the grouped clear, and the read-back drops the row.
 * - Clear is unavailable on a channel-addressed radio whose profile keeps
 *   the legacy clear form (IC-7610, the number grid): the server withholds
 *   the `memory_clear` tag (MOR-6388), so the Clear button stays in place,
 *   disabled with "Not available on this radio yet" — clicking it opens no
 *   dialog and sends no `memory_clear`.
 * - Store/Clear on a channel-addressed radio without a list whose profile
 *   declares the documented clear form (IC-7300, the number grid): the
 *   pickers list bare numbers — nothing is claimed about the slots — but
 *   the write still reads the one channel back and reports it (Stored /
 *   mismatch / not stored / Cleared / still stored).
 * - Store on a radio the server cannot read at all (IC-905, no memory
 *   section: the single read answers 404): the window says only what was
 *   sent ("Sent to N"); Clear is unavailable there too, with the same
 *   disabled button as the IC-7610.
 * - A radio without the write (FTX-1): no Store/Clear buttons anywhere,
 *   even with stored channels listed.
 */

// MOR-6803: on CI runners the IC-705 rows take 16-37 s of the 60 s limit (2-3 s
// on a Mac); the cause is not known. A slow test prints where its time went,
// including the page's setup before the first step and its close after the last.
const SLOW_TEST_MS = 10_000;
let trail: string[] = [];
let trailStart = 0;

function lap(label: string): void {
  trail.push(`${label}@${Date.now() - trailStart}ms`);
}

// EXPERIMENT (MOR-6803): this file needs no WebGL. Without the config's
// SwiftShader flags the browser draws in plain software.
test.use({ launchOptions: { args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] } });

let stallProbe: ReturnType<typeof setTimeout> | undefined;

/** CPU ticks (user + system) and the Chrome process type of a Linux process. */
function processFacts(pid: string): { ticks: number; type: string } {
  try {
    const stat = readFileSync(`/proc/${pid}/stat`, 'utf8');
    const fields = stat.slice(stat.lastIndexOf(')') + 2).split(' ');
    // Only the --type= switch is read from the command line, nothing else.
    const type = /--type=([a-z-]+)/.exec(readFileSync(`/proc/${pid}/cmdline`, 'utf8'))?.[1] ?? '';
    return { ticks: Number(fields[11]) + Number(fields[12]), type };
  } catch {
    return { ticks: 0, type: '' };
  }
}

/** What the host is busy with: load and the busiest programs over the next second. */
function hostSnapshot(): string {
  const listed = execFileSync('ps', ['-A', '-o', 'pid=,pcpu=,comm='], { encoding: 'utf8' })
    .split('\n')
    .map((line) => line.trim().split(/\s+/))
    .filter((fields) => fields.length >= 3)
    .sort((a, b) => Number(b[1]) - Number(a[1]))
    .slice(0, 8)
    .map(([pid, average, ...name]) => ({ pid, average, name: name.join(' ').split('/').pop(), before: processFacts(pid) }));
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 1_000);
  const busiest = listed.map((entry) => {
    const now = processFacts(entry.pid).ticks - entry.before.ticks; // 100 ticks a second
    return `${entry.name}${entry.before.type ? `(${entry.before.type})` : ''} now ${now}% average ${entry.average}%`;
  });
  return `load ${loadavg().map((n) => n.toFixed(1)).join('/')} on ${availableParallelism()} cpus; ${busiest.join(' | ')}`;
}

// No fixtures here, so the clock starts before the page exists.
test.beforeEach(() => {
  trail = [];
  trailStart = Date.now();
  stallProbe = setTimeout(() => lap(`still no page [${hostSnapshot()}]`), 8_000);
});

test.beforeEach(({ context: _context }) => {
  lap('context ready');
});

test.beforeEach(({ page }) => {
  clearTimeout(stallProbe);
  lap('page ready');
  page.on('requestfinished', (request) => {
    const took = Math.round(request.timing().responseEnd);
    if (took > 1_000) lap(`slow ${new URL(request.url()).pathname} (${took}ms)`);
  });
  page.on('websocket', (socket) => {
    const name = new URL(socket.url()).pathname;
    lap(`ws ${name}`);
    socket.on('close', () => lap(`ws closed ${name}`));
  });
});

test.afterEach(async ({ context }) => {
  lap('steps done');
  await context.close();
  lap('page closed');
  if (Date.now() - trailStart > SLOW_TEST_MS) {
    console.log(`[memory-journey] slow test: ${trail.join(', ')}`);
  }
});

interface WsCommandRecord {
  id: string;
  name: string;
  params: Record<string, unknown>;
}

// Adapted from operator-journey.spec.ts (same file-local pattern: importing
// that spec would register its tests). Keeps the id, name and params of each
// outgoing command frame and the id of each incoming ok response.
async function installWebSocketInterceptor(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const win = window as Window & {
      __WS_COMMANDS__?: WsCommandRecord[];
      __WS_ACKS__?: string[];
    };
    win.__WS_COMMANDS__ = [];
    win.__WS_ACKS__ = [];
    const OriginalWebSocket = window.WebSocket;

    class InterceptedWebSocket extends OriginalWebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols as never);
        this.addEventListener('message', (event: MessageEvent) => {
          if (typeof event.data !== 'string') return;
          try {
            const parsed = JSON.parse(event.data) as Record<string, unknown>;
            if (parsed.type === 'response' && parsed.ok === true) {
              win.__WS_ACKS__?.push(String(parsed.id));
            }
          } catch {
            // Ignore non-JSON frames.
          }
        });
        const originalSend = this.send.bind(this);
        this.send = (data: string | ArrayBufferLike | Blob | ArrayBufferView) => {
          if (typeof data === 'string') {
            try {
              const parsed = JSON.parse(data) as Record<string, unknown>;
              if (parsed.type === 'cmd' || parsed.type === 'command') {
                win.__WS_COMMANDS__?.push({
                  id: String(parsed.id),
                  name: String(parsed.name),
                  params: (parsed.params ?? {}) as Record<string, unknown>,
                });
              }
            } catch {
              // Ignore non-JSON frames.
            }
          }
          return originalSend(data);
        };
      }
    }

    Object.setPrototypeOf(InterceptedWebSocket, OriginalWebSocket);
    Object.defineProperty(InterceptedWebSocket, 'CONNECTING', { value: OriginalWebSocket.CONNECTING });
    Object.defineProperty(InterceptedWebSocket, 'OPEN', { value: OriginalWebSocket.OPEN });
    Object.defineProperty(InterceptedWebSocket, 'CLOSED', { value: OriginalWebSocket.CLOSED });
    Object.defineProperty(InterceptedWebSocket, 'CLOSING', { value: OriginalWebSocket.CLOSING });
    window.WebSocket = InterceptedWebSocket as typeof WebSocket;
  });
}

const MEMORY_COMMANDS = ['set_memory_mode', 'memory_write', 'memory_to_vfo', 'memory_clear'];

/** The memory command frames the page has sent so far as {name, params}, in send order. */
async function sentMemoryCommands(page: Page): Promise<Array<{ name: string; params: Record<string, unknown> }>> {
  return page.evaluate((names) => {
    const win = window as Window & { __WS_COMMANDS__?: WsCommandRecord[] };
    return (win.__WS_COMMANDS__ ?? [])
      .filter((command) => names.includes(command.name))
      .map(({ name, params }) => ({ name, params }));
  }, MEMORY_COMMANDS);
}

/** Ids of the ok responses the server has sent to the page so far, in arrival order. */
async function receivedAcks(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const win = window as Window & { __WS_ACKS__?: string[] };
    return win.__WS_ACKS__ ?? [];
  });
}

async function expectServerMain(
  page: Page,
  expected: { freqHz?: number; mode?: string },
): Promise<void> {
  await expect
    .poll(async () => (await page.request.get('/api/v1/state')).json())
    .toMatchObject({ main: expected });
}

/** Open the memory dialog from the zone's Memory button. */
async function openMemory(page: Page): Promise<Locator> {
  await page.getByTestId('memory-open').click({ timeout: 5_000 });
  const memoryWindow = page.getByRole('dialog', { name: 'Memory' }).getByTestId('memory-window');
  await expect(memoryWindow).toBeVisible();
  return memoryWindow;
}

/** Escape closes the memory dialog and hands the page back. */
async function closeMemory(page: Page): Promise<void> {
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog', { name: 'Memory' })).toHaveCount(0);
  await expect(page.getByTestId('memory-window')).toHaveCount(0);
}

async function openMemorySurface(page: Page) {
  await installWebSocketInterceptor(page);
  lap('goto');
  await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded' });
  lap('loaded');
  await expect(page.locator('[role="status"][title="Control WebSocket: connected"]')).toBeVisible();
  lap('connected');
  // The window is not inline: only the Memory button is on the page.
  await expect(page.getByTestId('memory-open')).toBeVisible();
  await expect(page.getByTestId('memory-window')).toHaveCount(0);
  const memoryWindow = await openMemory(page);
  lap('memory open');
  return memoryWindow;
}

/**
 * Labels of the Store dialog's channel picker, in order. The Store/Clear
 * dialogs live OUTSIDE the window section (`.mw-dialog-host`), so this is
 * page-scoped — `memoryWindow.getByTestId` would never find them.
 */
async function storeOptionLabels(page: Page): Promise<string[]> {
  return page.getByTestId('mw-store-channel').evaluate(
    (select: HTMLSelectElement) => [...select.options].map((option) => option.text),
  );
}

/** The channel the Store dialog currently suggests. */
async function storeSuggestedChannel(page: Page): Promise<string> {
  return page.getByTestId('mw-store-channel').evaluate((select: HTMLSelectElement) => select.value);
}

const MEMORY_SCRIPT = 'tests/e2e/memory_journey_web_server.py';

function startMemoryServer(port: number, model: string, extra: string[] = []): Promise<JourneyServerHandle> {
  return startJourneyServer(port, 14_074_000, ['--model', model, ...extra], MEMORY_SCRIPT);
}

const IC7610_PORT = journeyPort(18771);

test.describe('memory seam, IC-7610 simulator (channel-addressed, verified write layout)', () => {
  test.use({ baseURL: `http://127.0.0.1:${IC7610_PORT}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    server = await startMemoryServer(IC7610_PORT, 'IC-7610');
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('switches tuning source from the keyboard, memory tag and V/M bridge', async ({ page }) => {
    await installWebSocketInterceptor(page);
    await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded' });
    const bridge = page.locator('[data-vfo-memory]');
    const tag = page.getByRole('button', { name: 'Return to VFO' });
    await expect(bridge).toBeEnabled();

    await page.keyboard.down('v');
    await page.keyboard.down('v'); // Browser key repeat.
    await page.keyboard.up('v');
    await expect(tag).toBeVisible();
    await tag.click({ timeout: 5_000 });
    await expect(tag).toHaveCount(0);

    await bridge.click({ timeout: 5_000 });
    await expect(tag).toBeVisible();

    const commands = await page.evaluate(() => {
      const win = window as Window & { __WS_COMMANDS__?: WsCommandRecord[] };
      return (win.__WS_COMMANDS__ ?? []).filter(({ name }) => name === 'set_memory_mode');
    });
    expect(commands.map(({ params }) => params)).toEqual([
      { source: 'memory' }, { source: 'vfo' }, { source: 'memory' },
    ]);
    await expect.poll(() => receivedAcks(page)).toEqual(expect.arrayContaining(
      commands.map(({ id }) => id),
    ));
    await tag.click({ timeout: 5_000 });
    await expect(tag).toHaveCount(0);
  });

  test('store from the window reads the channel back and says it is stored', async ({ page }) => {
    await openMemorySurface(page);
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });
    // The IC-7610 profile declares no memory_read capability: the window is
    // the number grid, and Store/Clear target bare numbers.
    await expect(page.getByTestId('mw-slot-3')).toHaveText('03');

    await expect(page.getByTestId('mw-store')).toBeVisible();
    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    // Bare numbers — the picker claims nothing about the slots.
    expect(await storeOptionLabels(page)).toContain('03');
    for (const label of await storeOptionLabels(page)) {
      expect(label).toMatch(/^\d\d$/);
    }
    await page.getByTestId('mw-store-channel').selectOption('3');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // The single-channel probe found the slot empty, so the write goes out
    // without a second question — and the read-back after it reports the
    // store, even though this radio has no channel list.
    await expect(page.getByTestId('mw-write-notice')).toContainText('Stored in 03.');
    await expect
      .poll(() => sentMemoryCommands(page))
      .toEqual([{ name: 'memory_write', params: { channel: 3 } }]);
    // The Store write never puts the radio on the channel.
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });
  });

  test('clear is unavailable on the legacy clear form: the button stays disabled and sends nothing', async ({ page }) => {
    await openMemorySurface(page);

    // MOR-6388: the IC-7610 profile keeps the legacy clear form, so the
    // server withholds the `memory_clear` tag and the window keeps the
    // Clear button in place — disabled with the reason, never silently gone.
    const clearOpen = page.getByTestId('mw-clear-open');
    await expect(clearOpen).toBeVisible();
    await expect(clearOpen).toHaveAttribute('aria-disabled', 'true');
    await expect(clearOpen).toHaveAttribute('title', 'Not available on this radio yet');
    await clearOpen.click({ force: true, timeout: 5_000 });
    // No dialog opens and nothing is sent.
    await expect(page.getByTestId('mw-clear-channel')).toHaveCount(0);
    await expect(page.getByTestId('mw-clear-ask')).toHaveCount(0);
    expect(await sentMemoryCommands(page)).toEqual([]);
  });

  test('Tab walks the Store dialog controls and wraps (MOR-6205, real browser)', async ({ page }) => {
    // jsdom never moves focus by itself, so the Tab cycle is proven here:
    // forward Tab must visit every control of the dialog and wrap around.
    await openMemorySurface(page);
    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    await expect(page.getByTestId('mw-store-channel')).toBeVisible();

    await page.getByTestId('mw-store-channel').focus();
    const stops: (string | null)[] = [];
    for (let i = 0; i < 6; i += 1) {
      await page.keyboard.press('Tab');
      stops.push(
        await page.evaluate(() => {
          const active = document.activeElement;
          if (!(active instanceof HTMLElement)) return null;
          if (active.closest('[data-testid="ui-dialog-panel"]') === null) return 'OUTSIDE';
          return active.getAttribute('data-testid');
        }),
      );
    }
    // Every stop stays inside the dialog …
    expect(stops).not.toContain('OUTSIDE');
    expect(stops).not.toContain(null);
    // … focus actually moved through the whole cycle — the picker, both
    // footer buttons and the header Close — and wrapped back to the picker.
    expect(new Set(stops)).toEqual(
      new Set(['mw-store-channel', 'mw-store-cancel', 'mw-store-go', 'ui-dialog-close']),
    );
    expect(stops.indexOf('mw-store-channel')).toBeGreaterThan(0);
  });

  test('Escape on the focused Store select closes the Store dialog, not the memory window (MOR-6205, real browser)', async ({ page }) => {
    // Regression: the Store dialog opens with its channel select focused,
    // and Escape did nothing because the closed select claimed it. An open
    // native select popup handles Escape inside the browser, so the keydown
    // the page sees here comes from the closed select and must close only
    // the Store dialog.
    await openMemorySurface(page);
    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    await expect(page.getByTestId('mw-store-channel')).toBeVisible();
    await page.getByTestId('mw-store-channel').focus();
    await page.keyboard.press('Escape');
    await expect(page.getByTestId('mw-store-channel')).toHaveCount(0);
    await expect(page.getByTestId('memory-window')).toBeVisible();
    await expect(page.getByTestId('mw-store')).toBeVisible();
  });
});

const IC7610_SPOIL_PORT = journeyPort(18775);

test.describe('memory seam, IC-7610 simulator: the read-back disagrees with what was sent', () => {
  test.use({ baseURL: `http://127.0.0.1:${IC7610_SPOIL_PORT}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    // Channel 6 is stored with 7.100.000 LSB and spoils writes 1 kHz up, so
    // the read-back after a Store mismatches what the window sent.
    server = await startMemoryServer(IC7610_SPOIL_PORT, 'IC-7610', [
      '--seed', '0:6=7100000,LSB',
      '--spoil', '0:6',
    ]);
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('the window says the slot holds something else, not what was sent', async ({ page }) => {
    await openMemorySurface(page);
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });

    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    await page.getByTestId('mw-store-channel').selectOption('6');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // The stored question names what is there now.
    await expect(page.getByTestId('mw-store-ask')).toContainText('7.100');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // The read-back disagrees: the window says plainly what the slot holds
    // instead of claiming the store.
    await expect(page.getByTestId('mw-write-notice')).toContainText('not what was sent');
    await expect(page.getByTestId('mw-write-notice')).toContainText('14.075');
    // And the Store write never put the radio on the channel: the VFO is
    // still where the operator left it.
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });
  });
});

const IC7300_PORT = journeyPort(18779);

// The IC-7300 is channel-addressed with no channel list like the IC-7610,
// but its profile declares the documented clear form — so the server keeps
// the `memory_clear` tag and the number-grid Clear dialog stays enabled.
// The number-grid clear-dialog coverage lives here (MOR-6388).
test.describe('memory seam, IC-7300 simulator (channel-addressed, documented clear form)', () => {
  test.use({ baseURL: `http://127.0.0.1:${IC7300_PORT}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    server = await startMemoryServer(IC7300_PORT, 'IC-7300');
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('clear from the grid dialog asks once and the read-back reports it cleared', async ({ page }) => {
    await openMemorySurface(page);

    const clearOpen = page.getByTestId('mw-clear-open');
    await expect(clearOpen).toBeVisible();
    // Enabled here — unlike the legacy-form IC-7610, this radio publishes
    // the `memory_clear` tag.
    await expect(clearOpen).not.toHaveAttribute('aria-disabled', 'true');
    await clearOpen.click({ timeout: 5_000 });
    await page.getByTestId('mw-clear-channel').selectOption('3');
    // The dialog itself is the one question.
    await expect(page.getByTestId('mw-clear-ask')).toContainText('Clear 03?');
    await page.getByTestId('mw-clear-go').click({ timeout: 5_000 });

    await expect(page.getByTestId('mw-write-notice')).toContainText('Cleared 03.');
    await expect
      .poll(() => sentMemoryCommands(page))
      .toEqual([{ name: 'memory_clear', params: { channel: 3 } }]);
  });
});

const IC905_PORT = journeyPort(18776);

test.describe('memory seam, IC-905 simulator (no memory section: the single read answers 404)', () => {
  test.use({ baseURL: `http://127.0.0.1:${IC905_PORT}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    server = await startMemoryServer(IC905_PORT, 'IC-905');
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('store from the window says only what was sent (the radio cannot be read back)', async ({ page }) => {
    await openMemorySurface(page);
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });
    // No memory section, no list, no Clear tag: the number grid with Store
    // and a disabled Clear (MOR-6388: the window keeps the button in place
    // with the Clear-unavailable reason instead of hiding it).
    await expect(page.getByTestId('mw-slot-3')).toHaveText('03');
    const clearOpen = page.getByTestId('mw-clear-open');
    await expect(clearOpen).toBeVisible();
    await expect(clearOpen).toHaveAttribute('aria-disabled', 'true');
    await expect(clearOpen).toHaveAttribute('title', 'Not available on this radio yet');

    await expect(page.getByTestId('mw-store')).toBeVisible();
    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    // Bare numbers — the picker claims nothing about the slots.
    expect(await storeOptionLabels(page)).toContain('03');
    await page.getByTestId('mw-store-channel').selectOption('3');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // The probe cannot tell what is there (the single read answers 404),
    // so the question says so honestly …
    await expect(page.getByTestId('mw-store-ask')).toContainText('cannot tell');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // … and the read-back after the write answers the same 404, so the
    // window reports only what was sent.
    await expect(page.getByTestId('mw-write-notice')).toContainText('Sent to 03.');
    await expect
      .poll(() => sentMemoryCommands(page))
      .toEqual([{ name: 'memory_write', params: { channel: 3 } }]);
    // The Store write never puts the radio on the channel.
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });
  });
});

const IC705_PORT = journeyPort(18772);

// Group 0 channel 5 is stored, channel 7 reports but undecodable, the rest
// is empty — one page with a stored, an unreadable and an empty slot.
const IC705_SEED = [
  '--seed', '0:5=14074000,USB',
  '--unreadable', '0:7',
];

test.describe('memory seam, IC-705 simulator (group-addressed, verified write layout)', () => {
  test.use({ baseURL: `http://127.0.0.1:${IC705_PORT}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    server = await startMemoryServer(IC705_PORT, 'IC-705', IC705_SEED);
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('the picker never offers a stored or unreadable slot as free, and suggests an empty one', async ({ page }) => {
    await openMemorySurface(page);
    // Both seeded entries are listed before the dialog opens.
    await expect(page.getByTestId('mw-row-radio/0/5')).toBeVisible();
    await expect(page.getByTestId('mw-row-radio/0/7')).toBeVisible();

    await expect(page.getByTestId('mw-store')).toBeVisible();
    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    const labels = await storeOptionLabels(page);
    // The stored slot shows what it holds, the unreadable one says so, an
    // empty one says Empty — none is ever labelled free.
    expect(labels).toContain('05 · 14.074 000');
    expect(labels).toContain('07 · Unreadable');
    expect(labels).toContain('06 · Empty');
    for (const label of labels) expect(label.toLowerCase()).not.toContain('free');
    // The suggestion is a genuinely empty channel — never 5 or 7.
    const suggested = await storeSuggestedChannel(page);
    expect(['5', '7']).not.toContain(suggested);
    expect(labels[Number(suggested)]).toContain('Empty');
    await page.getByTestId('mw-store-cancel').click({ timeout: 5_000 });
  });

  test('store into an empty channel asks nothing and the read-back updates the row', async ({ page }) => {
    const memoryWindow = await openMemorySurface(page);
    await expect(memoryWindow.getByTestId('mw-row-radio/0/5')).toBeVisible();

    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    await page.getByTestId('mw-store-channel').selectOption('6');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // No question for the empty channel: the write goes out at once and the
    // read-back lands in the notice and in the list.
    await expect(page.getByTestId('mw-write-notice')).toContainText('Stored in Group 0 · 06.');
    await expect(memoryWindow.getByTestId('mw-row-radio/0/6')).toBeVisible();
    // One addressed write names the chosen slot.
    await expect
      .poll(() => sentMemoryCommands(page))
      .toEqual([{ name: 'memory_write', params: { channel: 6, group: 0 } }]);
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });
  });

  test('store into a stored channel asks once, naming what is there', async ({ page }) => {
    await openMemorySurface(page);
    await expect(page.getByTestId('mw-row-radio/0/5')).toBeVisible();

    const before = await sentMemoryCommands(page);
    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    await page.getByTestId('mw-store-channel').selectOption('5');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // The question — not a send.
    await expect(page.getByTestId('mw-store-ask')).toContainText('already holds');
    await expect(page.getByTestId('mw-store-ask')).toContainText('14.074');
    expect(await sentMemoryCommands(page)).toEqual(before);
    // The one question answered: the write goes out and the read-back lands.
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });
    await expect(page.getByTestId('mw-write-notice')).toContainText('Stored in Group 0 · 05.');
    await expect
      .poll(() => sentMemoryCommands(page))
      .toEqual([
        ...before,
        { name: 'memory_write', params: { channel: 5, group: 0 } },
      ]);
  });

  test('store into an unreadable channel asks that its content cannot be read', async ({ page }) => {
    await openMemorySurface(page);
    await expect(page.getByTestId('mw-row-radio/0/7')).toBeVisible();

    const before = await sentMemoryCommands(page);
    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    await page.getByTestId('mw-store-channel').selectOption('7');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // The unreadable question says its content cannot be read — not a send.
    await expect(page.getByTestId('mw-store-ask')).toContainText('cannot report');
    expect(await sentMemoryCommands(page)).toEqual(before);
    // Answered: the write goes out, but the slot still cannot be read back,
    // and the window says so plainly instead of claiming a store.
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });
    await expect(page.getByTestId('mw-write-notice')).toContainText('could not be read back');
  });

  test('store into the chosen group lands in that group, not the shown one', async ({ page }) => {
    await openMemorySurface(page);
    await expect(page.getByTestId('mw-row-radio/0/5')).toBeVisible();

    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    await page.getByTestId('mw-store-group').selectOption('1');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // Group 1 was never listed: the probe reads that one channel, finds it
    // empty, and stores without a question — into group 1.
    await expect(page.getByTestId('mw-write-notice')).toContainText('Stored in Group 1 · 00.');
    await expect
      .poll(() => sentMemoryCommands(page))
      .toEqual([{ name: 'memory_write', params: { channel: 0, group: 1 } }]);
  });

  test('clear from the row asks once and the read-back drops the row', async ({ page }) => {
    const memoryWindow = await openMemorySurface(page);
    await expect(memoryWindow.getByTestId('mw-row-radio/0/5')).toBeVisible();

    await expect(memoryWindow.getByTestId('mw-clear-radio/0/5')).toBeEnabled();
    await memoryWindow.getByTestId('mw-clear-radio/0/5').click({ timeout: 5_000 });
    // The dialog itself is the one question.
    await expect(page.getByTestId('mw-clear-ask')).toContainText('Clear Group 0');
    await expect(page.getByTestId('mw-clear-ask')).toContainText('05');
    await page.getByTestId('mw-clear-go').click({ timeout: 5_000 });

    await expect(page.getByTestId('mw-write-notice')).toContainText('Cleared Group 0 · 05.');
    await expect(memoryWindow.getByTestId('mw-row-radio/0/5')).toHaveCount(0);
    await expect
      .poll(() => sentMemoryCommands(page))
      .toEqual([{ name: 'memory_clear', params: { channel: 5, group: 0 } }]);
  });

  test('clear from an unreadable row asks that its content cannot be read and clears', async ({ page }) => {
    const memoryWindow = await openMemorySurface(page);
    await expect(memoryWindow.getByTestId('mw-row-radio/0/7')).toBeVisible();

    // The unreadable row carries the same Clear button as the stored rows.
    await expect(memoryWindow.getByTestId('mw-clear-radio/0/7')).toBeEnabled();
    await memoryWindow.getByTestId('mw-clear-radio/0/7').click({ timeout: 5_000 });
    // The question says its content cannot be read — not a send.
    await expect(page.getByTestId('mw-clear-ask')).toContainText('cannot report');
    await page.getByTestId('mw-clear-go').click({ timeout: 5_000 });

    await expect(page.getByTestId('mw-write-notice')).toContainText('Cleared Group 0 · 07.');
    await expect(memoryWindow.getByTestId('mw-row-radio/0/7')).toHaveCount(0);
    await expect
      .poll(() => sentMemoryCommands(page))
      .toEqual([{ name: 'memory_clear', params: { channel: 7, group: 0 } }]);
  });
});

const IC705_MISMATCH_PORT = journeyPort(18778);

test.describe('memory seam, IC-705 simulator: Store in memory mode', () => {
  test.use({ baseURL: `http://127.0.0.1:${IC705_MISMATCH_PORT}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    server = await startMemoryServer(IC705_MISMATCH_PORT, 'IC-705', [
      '--seed', '0:5=7200000,LSB',
      '--seed', '0:6=7100000,LSB',
    ]);
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('an occupied target keeps its contents and the window reports a mismatch', async ({ page }) => {
    const window = await openMemorySurface(page);
    await expect(page.getByTestId('mw-row-radio/0/6')).toBeVisible();
    await window.getByTestId('mw-row-radio/0/5').locator(':scope > button').click({ timeout: 5_000 });
    await expectServerMain(page, { freqHz: 7_200_000, mode: 'LSB' });

    await page.getByTestId('mw-store').click({ timeout: 5_000 });
    await page.getByTestId('mw-store-channel').selectOption('6');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // The stored question names what is there now.
    await expect(page.getByTestId('mw-store-ask')).toContainText('7.100');
    await page.getByTestId('mw-store-go').click({ timeout: 5_000 });

    // The read-back disagrees: the window says plainly what the slot holds
    // instead of claiming the store.
    await expect(page.getByTestId('mw-write-notice')).toContainText('not what was sent');
    await expect(page.getByTestId('mw-write-notice')).toContainText('7.100');
    await expect(page.getByTestId('mw-write-notice')).toContainText('LSB');
    await expectServerMain(page, { freqHz: 7_100_000, mode: 'LSB' });
  });
});

const IC705_RECALL_PORT = journeyPort(18774);

test.describe('memory seam, IC-705 simulator: recall from the memory dialog', () => {
  const port = IC705_RECALL_PORT;
  test.use({ baseURL: `http://127.0.0.1:${port}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    // Two seeded channels: the VFO moves away through a recall of channel
    // 8, so every step of this test clicks the window. (The IC-705 is an
    // `ab` radio without `vfo_freq_direct`: it has no frequency entry
    // dialog to type into.)
    server = await startMemoryServer(port, 'IC-705', [
      '--seed', '0:5=14074000,USB',
      '--seed', '0:8=7100000,LSB',
    ]);
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('RECALL in the dialog puts the radio on the listed channel', async ({ page }) => {
    const memoryWindow = await openMemorySurface(page);
    await expect(memoryWindow.getByTestId('mw-row-radio/0/5')).toBeVisible();
    await expect(memoryWindow.getByTestId('mw-row-radio/0/8')).toBeVisible();
    // The row holds two buttons (the tune face and Clear): the face — the
    // row's direct button child — is the recall target.
    const faceOf = (row: string) => memoryWindow.getByTestId(row).locator(':scope > button');

    // Move the VFO away with a recall of channel 8, through the same
    // window: the simulator's operating frequency and mode become the
    // stored channel's.
    const away = faceOf('mw-row-radio/0/8');
    await expect(away).toBeEnabled();
    await away.click({ timeout: 5_000 });
    await expectServerMain(page, { freqHz: 7_100_000, mode: 'LSB' });

    // The radio's own list shows the seeded channel; RECALL sends the
    // grouped recall through the WebSocket to the server and the simulator.
    // The window open since `openMemorySurface` read the book BEFORE the
    // recalls, so close it (Escape) and reopen: the reopen refetches.
    await closeMemory(page);
    const reopened = await openMemory(page);
    const recall = reopened.getByTestId('mw-row-radio/0/5').locator(':scope > button');
    await expect(recall).toBeEnabled();
    await recall.click({ timeout: 5_000 });
    // MOR-5724: the profile declares recall, so the recall carries `recall`
    // and its reply is the radio's outcome, not an enqueue ACK.
    await expect
      .poll(() => sentMemoryCommands(page))
      .toEqual([
        { name: 'set_memory_mode', params: { channel: 8, group: 0, recall: true } },
        { name: 'set_memory_mode', params: { channel: 5, group: 0, recall: true } },
      ]);
    const recallCommands = await page.evaluate(() => {
      const win = window as Window & { __WS_COMMANDS__?: WsCommandRecord[] };
      return (win.__WS_COMMANDS__ ?? []).filter(({ name }) => name === 'set_memory_mode');
    });
    const recallCommand = recallCommands[recallCommands.length - 1];
    await expect.poll(async () => (await receivedAcks(page)).includes(recallCommand.id)).toBe(true);
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });
  });
});

// The smallest desktop window: below 640 px on either side the mobile
// layout takes over (App.svelte), and it shows no memory surface at all.
const NARROW = { width: 660, height: 660 };

test.describe('memory dialog at a narrow width', () => {
  test.use({ baseURL: `http://127.0.0.1:${IC705_RECALL_PORT}`, viewport: NARROW });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    // Enough stored channels that the rows overflow the dialog body.
    // (MOR-6204: no show-empty checkbox any more — the window lists only
    // what the radio reports.)
    const extra: string[] = [];
    for (let channel = 10; channel < 25; channel += 1) {
      extra.push('--seed', `0:${channel}=14074000,USB`);
    }
    server = await startMemoryServer(IC705_RECALL_PORT, 'IC-705', extra);
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('the dialog fits the viewport and its list scrolls inside it', async ({ page }) => {
    await installWebSocketInterceptor(page);
    await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded' });
    await expect(page.locator('[role="status"][title="Control WebSocket: connected"]')).toBeVisible();
    await page.getByTestId('memory-open').scrollIntoViewIfNeeded();
    const memoryWindow = await openMemory(page);
    await expect(memoryWindow.getByTestId('mw-row-radio/0/10')).toBeVisible();
    const dialog = page.getByRole('dialog', { name: 'Memory' });
    const box = await dialog.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(NARROW.width);
    expect(box!.y).toBeGreaterThanOrEqual(0);
    expect(box!.y + box!.height).toBeLessThanOrEqual(NARROW.height);
    // The rows scroll inside the dialog body, not the page behind it.
    const scrolls = await dialog.getByTestId('memory-window')
      .evaluate((node) => {
        const rows = node.querySelector('.mw-rows');
        return rows !== null && rows.scrollHeight > rows.clientHeight;
      });
    expect(scrolls).toBe(true);
    await expect(memoryWindow.getByTestId('mw-close')).toBeInViewport();
    await closeMemory(page);
  });
});

const FTX1_PORT = journeyPort(18773);

test.describe('memory seam, FTX-1 simulator (no verified write layout)', () => {
  test.use({ baseURL: `http://127.0.0.1:${FTX1_PORT}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    server = await startMemoryServer(FTX1_PORT, 'FTX-1', ['--seed', '0:3=14074000,USB']);
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('the listed channels offer no Store or Clear button', async ({ page }) => {
    const memoryWindow = await openMemorySurface(page);
    // The radio's own list still reads: the seeded channel is listed …
    await expect(memoryWindow.getByTestId('mw-row-radio/0/3')).toBeVisible();
    // … but the FTX-1 has no channel write, so the window offers neither
    // a Store button nor any Clear — on the toolbar or on the row.
    await expect(page.getByTestId('mw-store')).toHaveCount(0);
    await expect(page.getByTestId('mw-clear-open')).toHaveCount(0);
    await expect(memoryWindow.locator('[data-testid^="mw-clear-radio/"]')).toHaveCount(0);
    // And nothing was sent behind the window's back.
    expect(await sentMemoryCommands(page)).toEqual([]);
  });
});

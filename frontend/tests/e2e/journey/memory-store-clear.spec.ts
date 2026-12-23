import { expect, test, type Locator, type Page } from '@playwright/test';
import { journeyPort, startJourneyServer, type JourneyServerHandle } from './server-process';

/**
 * MOR-3644: the memory Store/Clear path end-to-end through the real
 * WebServer into a simulator radio — browser UI click or raw control socket
 * -> WebSocket (set_memory_mode / memory_write / memory_clear) -> server
 * handler (src/rigplane/web/handlers/control.py _enqueue_rc_memory) ->
 * command queue drain -> the fake's MemoryCapable surface. Every radio here
 * is simulated (tests/e2e/memory_journey_web_server.py, MemoryJourneyRadio);
 * nothing in this spec can touch hardware. The fake stands in for the real
 * Icom backend's memory surface (src/rigplane/runtime/radio.py IcomRadio:
 * set_memory_mode / memory_write / memory_to_vfo / memory_clear /
 * read_memory_entries — CI-V 0x08 select, 0x09 write-VFO-to-memory, 0x0A
 * memory-to-VFO, the profile-declared clear, the 1A 00 read).
 *
 * MOR-6204: the new Memory window lists, searches and recalls only — Store,
 * Clear, save, edit and import have no UI in this release. Where the old
 * panel clicked, this spec now seeds and clears over a raw control socket
 * (the same frame names and params the panel sent, asserted on the reply
 * and on the listing readback); where the new window recalls, the UI click
 * still crosses the seam and the frames are still asserted on the page's
 * own socket.
 *
 * Behaviour pins this spec owns (all simulated):
 *
 * - The Store path dispatches set_memory_mode{channel} and then
 *   memory_write{} — the radio-side CI-V 0x09 "write the current VFO into
 *   the selected memory channel", NOT set_memory_contents. memory_write is
 *   deliberately NOT layout-gated: no host-built channel record crosses the
 *   wire (the radio encodes its own record from its current VFO), so the
 *   [memory].write_layout admission gate (admit_memory_write) does not apply
 *   to it. The FTX-1 scenario pins that: a profile with no write layout
 *   still Stores, while Clear — which DOES send a host-encoded clear frame
 *   whose form the layout declares — is refused memory_write_unverified.
 *
 * - The raw Store/Clear path never sends a memory group. On a
 *   channel-addressed radio (IC-7610) the server defaults the omitted group
 *   to 0 and the clear proceeds; on a group-addressed radio (IC-705) the
 *   same memory_clear{channel} frame is refused with "a group/band is
 *   required to address a memory channel on this radio" — the IC-705
 *   scenario pins both the refusal and the grouped form
 *   (memory_clear{channel, group:0}) that does clear.
 *
 * - The server holds the profile bound (IC-7610: 1-101) before enqueue.
 *
 * - The memory list is not on the page; the zone's Memory button opens it
 *   in a dialog, which a modal backdrop covers the rest of the page with,
 *   so the steps that tune the VFO close it first (Escape). A recall from
 *   the new window (the number-grid slot on the IC-7610, the radio row on
 *   the IC-705) crosses the same seam: set_memory_mode{channel[, group],
 *   recall: true} -> server -> the simulator, whose operating frequency and
 *   mode become the stored channel's (MOR-5724: on a profile that declares
 *   recall the handlers send the recall itself, with no memory_to_vfo
 *   behind it).
 */

interface WsCommandRecord {
  id: string;
  name: string;
  params: Record<string, unknown>;
}

interface WsRefusalRecord {
  id: string;
  error: string;
  message: string;
}

// Adapted from operator-journey.spec.ts (same file-local pattern: importing
// that spec would register its tests). Keeps the id, name and params of each
// outgoing command frame and the id, error and message of each incoming
// response frame with ok: false.
async function installWebSocketInterceptor(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const win = window as Window & {
      __WS_COMMANDS__?: WsCommandRecord[];
      __WS_REFUSALS__?: WsRefusalRecord[];
      __WS_ACKS__?: string[];
    };
    win.__WS_COMMANDS__ = [];
    win.__WS_REFUSALS__ = [];
    win.__WS_ACKS__ = [];
    const OriginalWebSocket = window.WebSocket;

    class InterceptedWebSocket extends OriginalWebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols as never);
        this.addEventListener('message', (event: MessageEvent) => {
          if (typeof event.data !== 'string') return;
          try {
            const parsed = JSON.parse(event.data) as Record<string, unknown>;
            if (parsed.type === 'response' && parsed.ok === false) {
              win.__WS_REFUSALS__?.push({
                id: String(parsed.id),
                error: String(parsed.error),
                message: String(parsed.message),
              });
            }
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
    Object.defineProperty(InterceptedWebSocket, 'CLOSING', { value: OriginalWebSocket.CLOSING });
    Object.defineProperty(InterceptedWebSocket, 'CLOSED', { value: OriginalWebSocket.CLOSED });
    window.WebSocket = InterceptedWebSocket as typeof WebSocket;
  });
}

/** Command frames with the given names the page has sent so far, in send order. */
async function sentCommands(page: Page, names: string[]): Promise<WsCommandRecord[]> {
  return page.evaluate((wanted) => {
    const win = window as Window & { __WS_COMMANDS__?: WsCommandRecord[] };
    return (win.__WS_COMMANDS__ ?? []).filter((command) => wanted.includes(command.name));
  }, names);
}

/** The id every `sendRawCommand` frame carries. */
const RAW_SOCKET_ID = 'e2e-raw-memory';

/**
 * The page's OWN socket: the interceptor sees the raw seeding socket too (it
 * is a page WebSocket like any other), so the frame assertions below filter
 * it out by its id — what remains is exactly what the UI sent.
 */
async function sentPageCommands(page: Page, names: string[]): Promise<WsCommandRecord[]> {
  return (await sentCommands(page, names)).filter(({ id }) => id !== RAW_SOCKET_ID);
}

const MEMORY_COMMANDS = ['set_memory_mode', 'memory_write', 'memory_to_vfo', 'memory_clear'];

/** The memory command frames the page's own socket has sent so far as {name, params}, in send order. */
async function sentMemoryCommands(page: Page): Promise<Array<{ name: string; params: Record<string, unknown> }>> {
  return (await sentPageCommands(page, MEMORY_COMMANDS)).map(({ name, params }) => ({ name, params }));
}

/** Ids of the ok responses the server has sent to the page so far, in arrival order. */
async function receivedAcks(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const win = window as Window & { __WS_ACKS__?: string[] };
    return win.__WS_ACKS__ ?? [];
  });
}

interface RawCommandReply {
  ok: boolean;
  error?: string;
  message?: string;
  result?: Record<string, unknown>;
}

/**
 * One command on a raw control socket of its own, answered by the real
 * server — the WS-seam half of the assertions the panel cannot express
 * (a grouped clear, an out-of-profile channel, a recall of a cleared
 * channel). The page's own interceptor also sees these frames.
 */
async function sendRawCommand(
  page: Page,
  name: string,
  params: Record<string, unknown>,
): Promise<RawCommandReply> {
  return page.evaluate(
    async ({ name: commandName, params: commandParams }) => {
      const url = new URL('/api/v1/ws', window.location.href);
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = new WebSocket(url);
      try {
        return await new Promise<RawCommandReply>((resolve, reject) => {
          const timer = setTimeout(() => reject(new Error('no response within 10 s')), 10_000);
          ws.addEventListener('open', () => {
            ws.send(JSON.stringify({ type: 'cmd', id: 'e2e-raw-memory', name: commandName, params: commandParams }));
          });
          ws.addEventListener('message', (event: MessageEvent) => {
            if (typeof event.data !== 'string') return;
            const parsed = JSON.parse(event.data) as Record<string, unknown>;
            if (parsed.type === 'response' && parsed.id === 'e2e-raw-memory') {
              clearTimeout(timer);
              resolve(parsed as unknown as RawCommandReply);
            }
          });
          ws.addEventListener('error', () => {
            clearTimeout(timer);
            reject(new Error('raw control socket errored'));
          });
        });
      } finally {
        ws.close();
      }
    },
    { name, params },
  );
}

async function expectServerMain(
  page: Page,
  expected: { freqHz?: number; mode?: string },
): Promise<void> {
  await expect
    .poll(async () => (await page.request.get('/api/v1/state')).json())
    .toMatchObject({ main: expected });
}

/** One stored channel as the listing API reads it back from the simulator. */
async function readMemoryEntry(page: Page, channel: number): Promise<Record<string, unknown> | null> {
  const response = await page.request.get(`/api/v1/memories?group=0&start=${channel}&count=1`);
  if (!response.ok()) return null;
  const body = (await response.json()) as { entries?: Array<Record<string, unknown>> };
  return body.entries?.[0] ?? null;
}

/** The readout renders MHz.kHz.Hz digit groups; compare the digits only. */
async function expectReadoutHz(readout: Locator, hz: number): Promise<void> {
  await expect
    .poll(async () => Number(((await readout.textContent()) ?? '').replace(/\D/g, '')))
    .toBe(hz);
}

/** Tune the active VFO through the frequency entry dialog (journey pattern). */
async function tuneViaEntry(page: Page, mhz: string): Promise<void> {
  await page.locator('.receiver-instrument [data-vfo-freq]').first().click({ timeout: 5_000 });
  await page.getByTestId('band-entry-input').fill(mhz);
  await expect(page.getByTestId('band-entry-set')).toBeEnabled();
  await page.getByTestId('band-entry-set').click({ timeout: 5_000 });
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
  await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded' });
  await expect(page.locator('[role="status"][title="Control WebSocket: connected"]')).toBeVisible();
  // The window is not inline: only the Memory button is on the page.
  await expect(page.getByTestId('memory-open')).toBeVisible();
  await expect(page.getByTestId('memory-window')).toHaveCount(0);
  return openMemory(page);
}

/** MOR-6204: Store and Clear have no UI in this release, so the spec seeds
 *  and clears over a raw control socket — the same frame names and params
 *  the old panel sent. */
async function storeVfoToChannel(page: Page, channel: number): Promise<void> {
  expect(await sendRawCommand(page, 'set_memory_mode', { channel })).toMatchObject({ ok: true });
  expect(await sendRawCommand(page, 'memory_write', {})).toMatchObject({ ok: true });
}

const MEMORY_SCRIPT = 'tests/e2e/memory_journey_web_server.py';

function startMemoryServer(port: number, model: string): Promise<JourneyServerHandle> {
  return startJourneyServer(port, 14_074_000, ['--model', model], MEMORY_SCRIPT);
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

    const commands = await sentCommands(page, ['set_memory_mode']);
    expect(commands.map(({ params }) => params)).toEqual([
      { source: 'memory' }, { source: 'vfo' }, { source: 'memory' },
    ]);
    await expect.poll(() => receivedAcks(page)).toEqual(expect.arrayContaining(
      commands.map(({ id }) => id),
    ));
  });

  test('store writes the VFO to the channel, recall reads it back, clear empties it', async ({ page }) => {
    await openMemorySurface(page);
    const readout = page.locator('.receiver-instrument [data-vfo-freq]').first();
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });
    // The IC-7610 profile declares no memory_read capability: the listing
    // API is off for this radio, so read-back below goes through a recall.
    const listing = await page.request.get('/api/v1/memories?group=0&start=1&count=1');
    expect(listing.status()).toBe(404);
    // The open dialog's modal backdrop covers the VFO steps below; the
    // window is reopened (and reads again) right before the recall click.
    await closeMemory(page);

    // Store the active VFO (14.074.000 USB) into empty channel 1 over the
    // raw socket (MOR-6204: no Store UI in this release):
    // set_memory_mode{channel:1} then memory_write{} — the radio-side
    // write-VFO-to-memory, not a host-built record.
    await storeVfoToChannel(page, 1);

    // Change BOTH frequency and mode, then recall channel 1 from the new
    // window's number grid: the simulator's stored contents come back
    // through the real seam (set_freq/set_mode inside the fake) into
    // /api/v1/state and the DOM. The mode leg makes the recall's set_mode
    // load-bearing — a frequency-only recall would pass with mode
    // restoration dropped.
    const modeKey = (name: string) => page.locator(`[data-testid="standard-mode-${name}"]`).getByRole('radio');
    await tuneViaEntry(page, '7.100');
    await modeKey('LSB').click({ timeout: 5_000 });
    await expectServerMain(page, { freqHz: 7_100_000, mode: 'LSB' });
    const memoryWindow = await openMemory(page);
    await memoryWindow.getByTestId('mw-slot-1').click({ timeout: 5_000 });
    // MOR-5724: the IC-7610 profile declares recall, so the recall itself
    // goes out and no memory_to_vfo behind it; the server answers once the
    // radio has gone to the channel.
    await expect.poll(() => sentMemoryCommands(page)).toEqual([
      { name: 'set_memory_mode', params: { channel: 1, recall: true } },
    ]);
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });
    await closeMemory(page);
    await expectReadoutHz(readout, 14_074_000);
    await expect(modeKey('USB')).toHaveAttribute('aria-checked', 'true');

    // Clear channel 1 over the raw socket (MOR-6204: no Clear UI in this
    // release). No group is sent; on this channel-addressed radio the
    // server defaults it to 0. The verified write layout admits the clear.
    await tuneViaEntry(page, '7.100');
    await expectServerMain(page, { freqHz: 7_100_000, mode: 'USB' });
    const clear = await sendRawCommand(page, 'memory_clear', { channel: 1 });
    expect(clear).toMatchObject({ ok: true, result: { channel: 1 } });

    // Read back empty. The probe (recall of the cleared channel) no-ops on
    // the simulator, so its execution is proven by a FIFO WITNESS instead
    // of a state diff: the probe's ok reply means it was ENQUEUED
    // (_enqueue_rc_memory returns only after q.put), and the witness
    // set_mode behind it lands on the same queue — when the witness's
    // effect is observed, the probe has been drained before it. The witness
    // changes the MODE only, so it cannot overwrite the probe's evidence:
    // had the Clear been dropped, the probe would have restored the stored
    // 14.074 MHz before the witness ran, and the final frequency assertion
    // would fail.
    const probe = await sendRawCommand(page, 'memory_to_vfo', { channel: 1 });
    expect(probe).toMatchObject({ ok: true, result: { channel: 1 } });
    const witness = await sendRawCommand(page, 'set_mode', { mode: 'LSB', receiver: 0 });
    expect(witness).toMatchObject({ ok: true });
    await expectServerMain(page, { freqHz: 7_100_000, mode: 'LSB' });
  });

  test('an out-of-range channel is refused before enqueue', async ({ page }) => {
    await openMemorySurface(page);

    // MOR-6204: the panel's 1-99 bound left with the Store UI. One seam
    // deeper the server still holds the profile bound: the IC-7610 admits
    // channels 1-101, so 102 is refused before anything is enqueued.
    const reply = await sendRawCommand(page, 'memory_clear', { channel: 102 });
    expect(reply).toMatchObject({
      ok: false,
      error: 'command_failed',
      message: 'channel must be 1-101, got 102',
    });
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

const IC705_PORT = journeyPort(18772);

test.describe('memory seam, IC-705 simulator (group-addressed, verified write layout)', () => {
  test.use({ baseURL: `http://127.0.0.1:${IC705_PORT}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    server = await startMemoryServer(IC705_PORT, 'IC-705');
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('store reads back through the listing API; the group-less clear is refused for want of a group', async ({ page }) => {
    await openMemorySurface(page);
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });

    // Store channel 5 over the raw socket (MOR-6204: no Store UI in this
    // release): set_memory_mode{channel:5} — note the ABSENT group — then
    // memory_write{}. The channel-only select is admitted (1-101).
    await storeVfoToChannel(page, 5);

    // The simulated radio-side write landed: this profile declares
    // memory_read, so the listing API reads the stored channel back.
    await expect.poll(() => readMemoryEntry(page, 5)).toMatchObject({
      group: 0,
      channel: 5,
      empty: false,
      frequencyHz: 14_074_000,
      mode: 'USB',
    });

    // Clear without a group: the same group-less frame the Store path sends
    // is refused here — the IC-705's memory is group-addressed, and the
    // server never defaults a group on such a radio (a channel-only clear
    // would silently hit group 0).
    const refused = await sendRawCommand(page, 'memory_clear', { channel: 5 });
    expect(refused).toMatchObject({
      ok: false,
      error: 'command_failed',
      message: 'a group/band is required to address a memory channel on this radio',
    });
    // The refusal kept the simulator's channel intact.
    await expect.poll(() => readMemoryEntry(page, 5)).toMatchObject({ channel: 5, empty: false });

    // A client that does send the group clears the channel for real.
    const reply = await sendRawCommand(page, 'memory_clear', { channel: 5, group: 0 });
    expect(reply).toMatchObject({ ok: true, result: { channel: 5 } });
    await expect.poll(() => readMemoryEntry(page, 5))
      .toEqual({ group: 0, channel: 5, empty: true, status: 'empty' });
  });
});

const IC705_RECALL_PORT = journeyPort(18774);

test.describe('memory seam, IC-705 simulator: recall from the memory dialog', () => {
  const port = IC705_RECALL_PORT;
  test.use({ baseURL: `http://127.0.0.1:${port}` });

  let server: JourneyServerHandle | undefined;
  test.beforeAll(async () => {
    server = await startMemoryServer(port, 'IC-705');
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('RECALL in the dialog puts the radio on the listed channel', async ({ page }) => {
    await openMemorySurface(page);
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });

    // A stored channel to recall: 14.074.000 USB into group 0 channel 5.
    await storeVfoToChannel(page, 5);
    await expect.poll(() => readMemoryEntry(page, 5)).toMatchObject({ channel: 5, empty: false });

    // Move the VFO away on a control socket of its own; the dialog stays open.
    expect(await sendRawCommand(page, 'set_freq', { freq: 7_100_000, receiver: 0 })).toMatchObject({ ok: true });
    expect(await sendRawCommand(page, 'set_mode', { mode: 'LSB', receiver: 0 })).toMatchObject({ ok: true });
    await expectServerMain(page, { freqHz: 7_100_000, mode: 'LSB' });

    // The radio's own list, read by the new window, shows the channel;
    // RECALL sends the grouped recall through the WebSocket to the server
    // and the simulator. The window open since `openMemorySurface` read the
    // book BEFORE the store, so close it (Escape) and reopen: the reopen
    // refetches and lists the stored channel.
    await closeMemory(page);
    const memoryWindow = await openMemory(page);
    const recall = memoryWindow.getByTestId('mw-row-radio/0/5').getByRole('button');
    await expect(recall).toBeEnabled();
    await recall.click({ timeout: 5_000 });
    // MOR-5724: the profile declares recall, so the recall carries `recall`
    // and its reply is the radio's outcome, not an enqueue ACK. (The store
    // pair went over the raw socket above; `sentPageCommands` filters that
    // socket's frames out, so what remains is the page's own recall only.)
    await expect.poll(async () => (await sentPageCommands(page, ['set_memory_mode'])).map(({ params }) => params))
      .toEqual([{ channel: 5, group: 0, recall: true }]);
    const recallCommand = (await sentPageCommands(page, ['set_memory_mode']))[0];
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
    server = await startMemoryServer(IC705_RECALL_PORT, 'IC-705');
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('the dialog fits the viewport and its list scrolls inside it', async ({ page }) => {
    await installWebSocketInterceptor(page);
    await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded' });
    await expect(page.locator('[role="status"][title="Control WebSocket: connected"]')).toBeVisible();
    // Seed enough stored channels that the rows overflow the dialog body.
    // (MOR-6204: no show-empty checkbox any more — the window lists only
    // what the radio reports.)
    for (let channel = 10; channel < 25; channel += 1) {
      await storeVfoToChannel(page, channel);
    }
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
    server = await startMemoryServer(FTX1_PORT, 'FTX-1');
  });
  test.afterAll(async () => {
    await server?.kill();
  });

  test('store is admitted (memory_write is not layout-gated); clear is refused memory_write_unverified', async ({ page }) => {
    await openMemorySurface(page);
    await expectServerMain(page, { freqHz: 14_074_000, mode: 'USB' });

    // Store channel 3 over the raw socket (MOR-6204: no Store UI in this
    // release): admitted even though the FTX-1 profile declares no
    // [memory].write_layout — memory_write is the radio-side
    // write-VFO-to-memory (the radio encodes its own record; nothing
    // host-built crosses the wire), so the layout gate does not apply to it.
    await storeVfoToChannel(page, 3);
    await expect.poll(() => readMemoryEntry(page, 3)).toMatchObject({
      channel: 3,
      empty: false,
      frequencyHz: 14_074_000,
      mode: 'USB',
    });

    // Clear over the raw socket: the host-encoded clear frame's form comes
    // from the write layout this profile does not declare, so the server
    // refuses before anything is enqueued — with the stable reason code.
    const refused = await sendRawCommand(page, 'memory_clear', { channel: 3 });
    expect(refused).toMatchObject({
      ok: false,
      error: 'memory_write_unverified',
      message: 'FTX-1 has no verified memory write layout: memory contents '
        + 'writes and clears are refused (declare [memory].write_layout in the profile)',
    });
    // And the simulated channel survived: the refusal never reached it.
    await expect.poll(() => readMemoryEntry(page, 3)).toMatchObject({ channel: 3, empty: false });
  });
});

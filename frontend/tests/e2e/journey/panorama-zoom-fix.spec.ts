import { writeFile } from 'node:fs/promises';
import {
  checkPassbandWithFailureDump, expectPassbandProbeReady, installSampler, passbandGaps, readPassbandTrace, settlePassband,
  watchScopeFrames,
} from './panorama-passband-probe';
import { createReadStream } from 'node:fs';
import { expect, test, type Page, type TestInfo } from '@playwright/test';
import type { WsCommand } from '../../../src/lib/types/protocol';
import type { ScopeSubscription } from '../../../src/lib/runtime/scope-view';
import { journeyPort, startJourneyServer } from './server-process';
import { parseScopeWriteReceipt } from './panorama-receipt';
import { awaitRenderPipeline, clickPanorama, expectPanoramaFrequency, observePanorama, openPanorama, reloadPanorama } from './panorama-ready';
import { expectPanoramaClean, expectPanoramaSettled, watchPanoramaErrors } from './panorama-guards';

// ── MOR-4392 ──
// Item 3 (owner, WebKit, real IC-705): after several ZOOM± and FIX on/off
// the MORE button on the panorama toolbar stopped responding until a page
// reload — a client-side effect loop or uncaught error. Item 2: in FIX the
// VFO marker vanished whenever a CENTER zoom/SPAN step had left a follow
// width behind. Item 4: the filter passband overlay disappeared after
// CTR ↔ FIX switching at ±250k. These specs pin all three on the harness.


async function scopeWriteReceipts(evidence: string) {
  let contents = '';
  for await (const chunk of createReadStream(evidence, { encoding: 'utf8' })) contents += chunk;
  return contents.trim().split('\n').filter(Boolean).map(parseScopeWriteReceipt);
}

for (const [index, [model, withFix]] of ([['IC-705', false], ['IC-7610', true]] as const).entries()) {
  test(`${model}: ZOOM/FIX churn keeps the MORE button alive with zero page errors (MOR-4392)`, async ({ page }, info) => {
    const port = journeyPort(18910 + index * 2);
    const evidence = info.outputPath('radio.jsonl');
    const server = await startJourneyServer(port, 14_250_000,
      ['--model', model, '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
    const watch = watchPanoramaErrors(page);
    const frames = watchScopeFrames(page);
    try {
      await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
      await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(10);
      const more = page.getByRole('button', { name: 'More scope controls' }).first();
      await clickPanorama(page, more);
      await expect(page.getByTestId('scope-more-panel')).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(page.getByTestId('scope-more-backdrop')).toBeHidden();
      for (let i = 0; i < 3; i++) await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
      for (let i = 0; i < 2; i++) await clickPanorama(page, page.getByTestId('scope-zoom-out').first());
      await page.keyboard.press('Escape');
      if (withFix) {
        // The FIX gesture writes scope mode 1 (owner rule); returning to CTR
        // writes mode 0. Neither may be followed by a flip the user did not
        // ask for.
        await clickPanorama(page, page.getByRole('radio', { name: 'FIX' }).first());
        await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
          (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(1);
        await clickPanorama(page, page.getByRole('radio', { name: 'CTR' }).first());
        await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
          (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(0);
        await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
        await page.keyboard.press('Escape');
      }
      // The owner's dead button: nothing may cover it and the click must open.
      const unobstructed = await more.evaluate((button) => {
        const rect = button.getBoundingClientRect();
        const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
        return hit === button || button.contains(hit);
      });
      expect(unobstructed).toBe(true);
      await clickPanorama(page, more);
      await expect(page.locator('[data-testid="scope-more-panel"]')).toBeVisible();
      expectPanoramaClean(watch);
    } finally {
      await server.kill();
    }
  });
}

test('IC-7610: FIX marker, axis and passband use the displayed window after a CENTER zoom (MOR-4392)', async ({ page }, info) => {
  const port = journeyPort(18914);
  const evidence = info.outputPath('radio.jsonl');
  const server = await startJourneyServer(port, 14_250_000,
    ['--model', 'IC-7610', '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
  const watch = watchPanoramaErrors(page);
  const frames = watchScopeFrames(page);
  try {
    await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
    await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(10);
    // A CENTER zoom leaves a requested width behind; it must not leak into
    // the FIX marker/viewport math. The displayed window is whatever the
    // server grants (on this branch the grant does not re-resolve on the
    // mode change — the server-side grant semantics are MOR-4385's); the
    // frontend rule under test is that marker, axis and passband are all
    // computed against the DISPLAYED window.
    await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
    await page.keyboard.press('Escape');
    // The CENTER zoom's one radio write is the span preset (0x15), and it
    // is issued only after the subscription update reaches the server —
    // under load that trails the click by more than the gap between the
    // click and a bare count. Merge-queue run 44739144536 read the
    // baseline one receipt early, the zoom's own 0x15 landed after it, and
    // the write-count assertion below reported that legitimate write as a
    // phantom third one (MOR-4214). The baseline is taken only once that
    // write has landed; what the FIX window may write is pinned exactly
    // further down instead of being inferred from a count.
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
      (receipt) => receipt.sub === 0x15).length).toBeGreaterThan(0);
    const writesBeforeFix = (await scopeWriteReceipts(evidence)).length;
    await clickPanorama(page, page.getByRole('radio', { name: 'FIX' }).first());
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
      (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(1);
    // Only frames the server pumped AFTER this write was observed are known
    // to carry the FIX window: the mode readback repaints the axis with
    // absolute labels one or more frames BEFORE the first post-write frame
    // arrives, so matching the axis against "the last received frame" in
    // that moment pins the OLD CENTER window (run 44770631929 read
    // [14.225, 14.275] that way and every later assertion ran against the
    // wrong window).
    const framesAtFixWrite = frames.length;
    const ticks = page.locator('.freq-axis .tick');
    await expect(ticks).toHaveCount(5);
    // Both edge labels in ONE read: two separate reads can straddle a
    // repaint and pair the old window's start with the new window's end.
    const windowOf = () => ticks.evaluateAll((elements) =>
      [Number(elements[0]?.textContent), Number(elements.at(-1)?.textContent)]);
    // FIX presentation (absolute tick labels) switches on with the scope-mode
    // reading, BEFORE the first post-write frame lands: for that moment the
    // axis reads the old ±25k window with absolute labels. So "absolute
    // labels" alone is not "the fixed window is displayed". With no crop
    // requested in FIX the displayed window is the granted frame window
    // itself — wait for exactly that, on a post-write frame.
    await expect.poll(async () => (await ticks.first().textContent()) ?? '').toMatch(/^\d{2}\.\d{3}$/);
    await expect.poll(async () => {
      const granted = frames.slice(framesAtFixWrite).at(-1)?.view
        .map((hz) => Number((hz / 1e6).toFixed(3)));
      return granted !== undefined && (await windowOf()).join('..') === granted.join('..');
    }).toBe(true);
    const [start, end] = await windowOf();
    expect(end).toBeGreaterThan(start);
    // The in-FIX DOM marker/passband are tuple-bound (the MOR-4345 evidence
    // state machine); their displayed-window math is pinned by the
    // SpectrumPanel component tests ('keeps the fixed window for the FIX
    // marker and passband after a CENTER zoom'). The tuple's own retirement
    // on the mode change is the item-4 defect, covered by the passband spec.
    // A ZOOM inside FIX is a client crop: the window narrows and NOTHING is
    // written to the radio — no mode flip, no span, no fixed-edge rewrite
    // (owner rules). MOR-4214: the crop also has to SURVIVE a stream-mode
    // dropout — a reconnect clears the frame context's mode while the
    // readback (and the radio) stay FIX, and with `fixed` keyed on the
    // frame mode the panel read that moment as "back in CENTER", wiped the
    // crop and repainted the follow window from this CENTER zoom's leftover
    // requested width ([14.225, 14.275] — run 44770631929 timed out here).
    // The panel now keys the radio-owned window on the observed readback;
    // this poll asserts the crop actually narrows the displayed window.
    await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
    await page.keyboard.press('Escape');
    await expect.poll(windowOf).not.toEqual([start, end]);
    const [cropStart, cropEnd] = await windowOf();
    expect(cropEnd - cropStart).toBeCloseTo((end - start) / 2, 2);
    expect(cropStart).toBeGreaterThanOrEqual(start - 0.001);
    expect(cropEnd).toBeLessThanOrEqual(end + 0.001);
    // Entering FIX writes EXACTLY the scope mode — 0x14 with mode 1, the
    // user's gesture — and nothing else: no second span write, no
    // fixed-edge rewrite, no output re-assert, and the ZOOM inside FIX
    // writes nothing at all (owner rules). The exact ordered set, not a
    // count: a count cannot name an intruding write, and it was a count
    // reading an in-flight write as an extra one that failed run
    // 44739144536.
    const inFixWrites = (await scopeWriteReceipts(evidence)).slice(writesBeforeFix);
    expect(inFixWrites.map(({ sub, data }) => ({ sub, data }))).toEqual([
      { sub: 0x14, data: [0, 1] },
    ]);
    // Back to CTR (a user gesture: the mode-0 write is correct). The FIX
    // crop pin survives while the VFO is inside it (MOR-4387 pin
    // semantics), so the marker returns with the passband tuple's recapture
    // rather than instantly.
    await clickPanorama(page, page.getByRole('radio', { name: 'CTR' }).first());
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
      (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(0);
    await expect(page.locator('.waterfall-content .tune-line')).toBeVisible({ timeout: 15_000 });
    expectPanoramaSettled(watch);
  } finally {
    await server.kill();
  }
});

test('IC-7610: FIX names the disabled SPAN reason and returns to CTR in one tap (MOR-4387 owner b4)', async ({ page }, info) => {
  const port = journeyPort(18918);
  const evidence = info.outputPath('radio.jsonl');
  const server = await startJourneyServer(port, 14_250_000,
    ['--model', 'IC-7610', '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
  const watch = watchPanoramaErrors(page);
  const frames = watchScopeFrames(page);
  try {
    await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
    await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(10);
    const spanStepper = page.getByTestId('scope-span').first();
    const spanUp = page.getByRole('button', { name: 'Increase scope span', exact: true }).first();
    await expect(spanUp).toBeEnabled();
    await expect(spanStepper).not.toHaveAttribute('title', /\n/);
    // Enter FIX: SPAN disables by design (MOR-4392) and now SAYS why.
    await clickPanorama(page, page.getByRole('radio', { name: 'FIX' }).first());
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
      (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(1);
    await expect(spanUp).toBeDisabled();
    await expect(spanStepper).toHaveAttribute('title', /\nSPAN works in CTR$/);
    const ctr = page.getByTestId('scope-span-ctr').first();
    await expect(ctr).toBeVisible();
    // The one-tap return writes scope mode 0 through the ordinary mode
    // command path — and SPAN works again.
    await clickPanorama(page, ctr);
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
      (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(0);
    await expect(spanUp).toBeEnabled();
    await expect(page.getByTestId('scope-span-ctr')).toHaveCount(0);
    expectPanoramaClean(watch);
  } finally {
    await server.kill();
  }
});

test('IC-7610: the real SPAN key in SCROLL-C writes the span only, no mode write (MOR-4451)', async ({ page }, info) => {
  const port = journeyPort(18950);
  const evidence = info.outputPath('radio.jsonl');
  const server = await startJourneyServer(port, 14_250_000,
    ['--model', 'IC-7610', '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
  const watch = watchPanoramaErrors(page);
  const frames = watchScopeFrames(page);
  try {
    await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
    await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(10);
    // Scroll C lives in the More panel's mode choice.
    await clickPanorama(page, page.getByRole('button', { name: 'More scope controls' }).first());
    await clickPanorama(page, page.getByRole('radio', { name: 'Scroll C' }).first());
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
      (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(2);
    // The press must meet the OBSERVED mode: wait for the radio read-back.
    await expect(page.getByRole('radio', { name: 'Scroll C' }).first()).toBeChecked();
    await page.keyboard.press('Escape');
    const spanDown = page.getByRole('button', { name: 'Decrease scope span', exact: true }).first();
    await expect(spanDown).toBeEnabled();
    const before = await scopeWriteReceipts(evidence);
    await clickPanorama(page, spanDown);
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).length - before.length,
      { timeout: 15_000 }).toBeGreaterThan(0);
    const fresh = (await scopeWriteReceipts(evidence)).slice(before.length);
    expect(fresh.filter((receipt) => receipt.sub === 0x15)).toHaveLength(1);
    expect(fresh.filter((receipt) => receipt.sub === 0x14)).toHaveLength(0);
    expectPanoramaClean(watch);
  } finally {
    await server.kill();
  }
});

test('IC-7610: passband overlay survives CTR↔FIX at ±250k, LSB 3 kHz, after a reload (MOR-4392)', async ({ page }, info) => {
  const port = journeyPort(18916);
  const evidence = info.outputPath('radio.jsonl');
  const server = await startJourneyServer(port, 14_250_000,
    ['--model', 'IC-7610', '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
  const watch = watchPanoramaErrors(page);
  const frames = watchScopeFrames(page);
  const radioState = async () => (await (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json()) as {
    main?: { freqHz?: number; mode?: string; filterWidth?: number };
  };
  const stepTo250k = async () => {
    await clickPanorama(page, page.getByRole('button', { name: 'Increase scope span', exact: true }).first());
    await clickPanorama(page, page.getByRole('button', { name: 'Increase scope span', exact: true }).first());
    await expect(page.getByTestId('scope-span-value').first()).toHaveText('±250k');
    await expect.poll(() => frames.at(-1)?.view).toEqual([14_000_000, 14_500_000]);
  };
  const expectPassband = async (widthHz: number) => {
    const overlay = page.locator('.waterfall-content .passband-overlay');
    const marker = page.locator('.waterfall-content .tune-line');
    // The passband tuple's evidence state machine (MOR-4345) retires on
    // mode/geometry changes and recaptures within a few seconds in CTR.
    await expect(overlay).toBeVisible({ timeout: 15_000 });
    await expect(marker).toBeVisible();
    const content = await page.locator('.waterfall-content').first().boundingBox();
    const band = await overlay.boundingBox();
    const line = await marker.boundingBox();
    expect(content).not.toBeNull(); expect(band).not.toBeNull(); expect(line).not.toBeNull();
    // The 3 kHz LSB passband sits LEFT of the carrier marker; its right edge
    // is the carrier and its width is widthHz/coverage of the panel (±1 px).
    expect(Math.abs(band!.width - (widthHz / 500_000) * content!.width)).toBeLessThanOrEqual(1);
    expect(Math.abs(band!.x + band!.width - (line!.x + line!.width / 2))).toBeLessThanOrEqual(2);
  };
  try {
    await installSampler(page);
    await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
    await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(10);
    // The harness models CI-V 1A 03 (DSP filter width) locally, so the
    // width is observed and the control is enabled.
    await expect.poll(async () => (await radioState()).main?.filterWidth).toBe(2400);
    await clickPanorama(page, page.locator('[data-testid="standard-mode-LSB"]').getByRole('radio'));
    await page.locator('[data-testid="filter-width"] input[type=range]').fill('3000');
    await expect.poll(radioState).toMatchObject({ main: { mode: 'LSB', filterWidth: 3000 } });
    await stepTo250k();
    await expectPassbandProbeReady(page, 0);
    await expectPassband(3000);
    // CTR → FIX → CTR: the passband keeps the same geometry afterwards.
    // (The FIX/CTR clicks are user gestures; their 0x14 writes are correct.)
    await clickPanorama(page, page.getByRole('radio', { name: 'FIX' }).first());
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
      (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(1);
    await clickPanorama(page, page.getByRole('radio', { name: 'CTR' }).first());
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(
      (receipt) => receipt.sub === 0x14).at(-1)?.data[1]).toBe(0);
    await expect.poll(() => frames.at(-1)?.view).toEqual([14_000_000, 14_500_000]);
    await expectPassbandProbeReady(page, 0);
    await expectPassband(3000);
    // A reload keeps the radio-side state; stepping back to ±250k must draw
    // the same overlay (the owner's loss survived a reload on build 1).
    const mark = frames.length;
    await reloadPanorama(page);
    await expectPassbandProbeReady(page, 0);
    await expect.poll(() => frames.length - mark, { timeout: 30_000 }).toBeGreaterThan(10);
    await expect.poll(radioState).toMatchObject({ main: { mode: 'LSB', filterWidth: 3000 } });
    await stepTo250k();
    await expectPassbandProbeReady(page, 0);
    await expectPassband(3000);
    expectPanoramaClean(watch);
  } finally {
    await server.kill();
  }
});

test('Horizontal scroll and axis scroll send no set_freq, a vertical notch sends one per plot (MOR-6998)', async ({ page }, info) => {
  const port = journeyPort(18945);
  const server = await startJourneyServer(port, 14_250_000,
    ['--model', 'IC-705', '--evidence', info.outputPath('radio.jsonl')], 'tests/e2e/panorama_web_server.py');
  const watch = watchPanoramaErrors(page);
  const commands: WsCommand[] = [];
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== '/api/v1/ws') return;
    socket.on('framesent', ({ payload }) => {
      if (typeof payload !== 'string') return;
      const message = JSON.parse(payload) as WsCommand;
      if (message.type === 'cmd' && message.name === 'set_freq') commands.push(message);
    });
  });
  try {
    await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
    await expect(page.locator('.waterfall-content .tune-line')).toBeVisible({ timeout: 30_000 });
    const start = commands.length;
    let steps = 0;
    for (const selector of ['.spectrum-area', '.waterfall-content', '.freq-axis']) {
      const surface = page.locator(selector);
      await expect(surface).toBeVisible();
      const box = await surface.boundingBox();
      if (!box) throw new Error(`Missing bounds for ${selector}`);
      await page.mouse.move(box.x + box.width * 0.35, box.y + box.height * 0.6);
      const wheel = async (x: number, y: number, tunes: boolean) => {
        const hit = await surface.evaluateHandle(element => {
          const receipt = { seen: false };
          element.addEventListener('wheel', () => { receipt.seen = true; }, { capture: true, once: true, passive: true });
          return receipt;
        });
        await page.mouse.wheel(x, y);
        await expect.poll(() => hit.evaluate(receipt => receipt.seen)).toBe(true);
        await hit.dispose();
        if (tunes) {
          steps++;
          await expect.poll(() => commands.length - start).toBe(steps);
        }
        await observePanorama(page, 300);
        expect(commands.slice(start)).toHaveLength(steps);
      };
      if (selector !== '.freq-axis') await wheel(50, 0, false);
      await wheel(0, -100, selector !== '.freq-axis');
    }
    expectPanoramaClean(watch);
  } finally { await server.kill(); }
});

interface FixCrop {
  port: number;
  radioState: () => Promise<{ main: { freqHz: number } }>;
  commands: WsCommand[];
  frames: ReturnType<typeof watchScopeFrames>;
  check: () => Promise<void>;
}

function watchCropRequests(page: Page) {
  const commands: WsCommand[] = [];
  const subscriptions: ScopeSubscription[] = [];
  page.on('websocket', socket => socket.on('framesent', ({ payload }) => {
    if (typeof payload !== 'string') return;
    const message = JSON.parse(payload) as WsCommand | (ScopeSubscription & { type: 'subscribe' });
    const path = new URL(socket.url()).pathname;
    if (path === '/api/v1/ws' && message.type === 'cmd') commands.push(message);
    if (path === '/api/v1/scope' && message.type === 'subscribe') subscriptions.push(message);
  }));
  return { commands, subscriptions };
}

// MOR-5264: keep the tuning gestures in separate rows per model. As one row they
// took 26-41 s on a healthy runner and passed the 60 s test timeout on a slow
// one. Each row does the whole setup and ends on the same whole-run assertions.
async function fixCropRow(
  page: Page, info: TestInfo, model: string, port: number, gestures: (crop: FixCrop) => Promise<void>,
) {
  const evidence = info.outputPath('radio.jsonl');
  const server = await startJourneyServer(port, 14_250_000,
    ['--model', model, '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
  const watch = watchPanoramaErrors(page);
  const frames = watchScopeFrames(page);
  const radioState = async () => (await (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json()) as { main: { freqHz: number } };
  const { commands, subscriptions } = watchCropRequests(page);
  try {
    await installSampler(page);
    await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
    await settlePassband(page, port);
    await clickPanorama(page, page.getByRole('radio', { name: 'FIX', exact: true }).first());
    await expect.poll(async () => (await scopeWriteReceipts(evidence)).filter(r => r.sub === 0x14).at(-1)?.data[1]).toBe(1);
    await expect(page.locator('.waterfall-content .passband-overlay')).toBeVisible();
    await expect.poll(() => frames.at(-1)?.view).toEqual([14_200_000, 14_300_000]);
    await expectPassbandProbeReady(page, 1);
    const writesBefore = (await scopeWriteReceipts(evidence)).length;
    const commandsBefore = commands.length;
    const subscriptionsBefore = subscriptions.length;
    const fromT = await page.evaluate(() => performance.now());
    for (let i = 0; i < 3; i++) await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
    await page.keyboard.press('Escape');
    const surface = page.locator('.waterfall-content');
    const check = async () => {
      await expect(surface.locator('.tune-line')).toBeVisible();
      await expect(surface.locator('.passband-overlay')).toBeVisible();
      const ticks = page.locator('.freq-axis .tick');
      const start = Number(await ticks.first().textContent()) * 1e6;
      const end = Number(await ticks.last().textContent()) * 1e6;
      expect(start).toBeGreaterThanOrEqual(14_200_000);
      expect(end).toBeLessThanOrEqual(14_300_000);
      expect(end - start).toBeLessThan(20_000);
    };
    await check();
    await gestures({ port, radioState, commands, frames, check });
    await observePanorama(page, 1000);
    const toT = await page.evaluate(() => performance.now());
    const samples = await page.evaluate(() => window.passbandSamples);
    const gaps = passbandGaps(samples, fromT, toT);
    await writeFile(info.outputPath('fix-follow-passband.json'), JSON.stringify({ model, gaps, samples }, null, 2));
    expect(samples.filter(sample => sample.t >= fromT && sample.t <= toT).length).toBeGreaterThan(20);
    for (const gap of gaps) expect(gap.frames, JSON.stringify(gap)).toBeLessThanOrEqual(1);
    for (const sample of samples.filter(sample => sample.t >= fromT && sample.t <= toT)) {
      expect(sample.gates?.viewStartHz).toBeGreaterThanOrEqual(14_200_000);
      expect(sample.gates?.viewEndHz).toBeLessThanOrEqual(14_300_000);
    }
    expect(commands.slice(commandsBefore).filter(cmd => cmd.name.startsWith('set_scope_'))).toEqual([]);
    expect((await scopeWriteReceipts(evidence)).length).toBe(writesBefore);
    expect(subscriptions.slice(subscriptionsBefore)).toEqual([]);
    expectPanoramaSettled(watch);
  } finally { await server.kill(); }
}

for (const [index, model] of ['IC-705', 'IC-7300'].entries()) {
  test(`${model}: pan on both plots, then tune the visible point (MOR-6998)`, async ({ page }, info) => {
    await fixCropRow(page, info, model, journeyPort(18946 + index), async ({ radioState, commands, frames, check }) => {
      const read = () => page.evaluate(() => window.passbandSamples.at(-1)?.gates);
      await expect.poll(read).toMatchObject({ viewStartHz: 14_243_750, viewEndHz: 14_256_250, freqHz: 14_250_000 });
      const start = commands.length;
      const plots = ['.spectrum-area', '.waterfall-content'];
      let left = 14_243_750;
      for (const [i, selector] of plots.entries()) {
        const plot = page.locator(selector);
        const box = (await plot.boundingBox())!;
        const width = await plot.evaluate(el => el.clientWidth);
        const dx = Math.round(width * (i === 0 ? 0.1 : -0.2));
        await page.mouse.move(box.x + box.width * 0.8, box.y + box.height * 0.6);
        await page.mouse.wheel(dx, 0);
        left += dx * 12_500 / width;
        await expect.poll(async () => (await read())?.viewStartHz).toBeCloseTo(left, 3);
        const count = frames.length;
        await observePanorama(page, 300);
        await expect.poll(() => frames.length).toBeGreaterThan(count);
        await check();
        const after = (await read())!;
        expect(after.viewStartHz).toBeCloseTo(left, 3);
        expect(after.viewEndHz).toBeCloseTo(left + 12_500, 3);
        expect(after.freqHz).toBe(14_250_000);
        expect((await radioState()).main.freqHz).toBe(14_250_000);
        expect(commands.slice(start)).toEqual([]);
      }
      const box = (await page.locator(plots[index]!).boundingBox())!;
      const freq = 14_252_000;
      await page.mouse.click(box.x + box.width * (freq - left) / 12_500, box.y + box.height * 0.6);
      await expect.poll(async () => (await radioState()).main.freqHz).toBe(freq);
      await expectPanoramaFrequency(page, freq);
      await expectPassbandProbeReady(page, 1);
      expect(commands.slice(start)).toEqual([expect.objectContaining({
        name: 'set_freq', params: expect.objectContaining({ freq }),
      })]);
    });
  });

  test(`${model}: FIX crop follows arrows and wheel (MOR-4387)`, async ({ page }, info) => {
    await fixCropRow(page, info, model, journeyPort(18940 + index * 2), async ({ port, radioState, check }) => {
      const beforeArrowsHz = (await radioState()).main.freqHz;
      for (let i = 0; i < 12; i++) {
        await page.keyboard.press('ArrowRight', { delay: 150 });
      }
      await expect.poll(async () => (await radioState()).main.freqHz).toBe(beforeArrowsHz + 12_000);
      await expectPanoramaFrequency(page, beforeArrowsHz + 12_000);
      await expectPassbandProbeReady(page, 1);
      await check();
      const box = await awaitRenderPipeline(page);
      await page.mouse.move(box.x + box.width / 2, box.y + box.height * 0.7);
      await page.mouse.wheel(0, -120);
      await expect.poll(async () => (await (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json()).main.freqHz).toBeGreaterThan(14_262_000);
      await check();
    });
  });

  test(`${model}: FIX crop follows click-tune and drag-to-tune (MOR-4387)`, async ({ page }, info) => {
    await fixCropRow(page, info, model, journeyPort(18941 + index * 2), async ({ radioState, commands, check }) => {
      // The click lands on a crop that a wheel step has already retuned.
      let box = await awaitRenderPipeline(page);
      const beforeWheelHz = (await radioState()).main.freqHz;
      await page.mouse.move(box.x + box.width / 2, box.y + box.height * 0.7);
      await page.mouse.wheel(0, -120);
      await expect.poll(async () => (await radioState()).main.freqHz).toBeGreaterThan(beforeWheelHz);
      await check();
      box = await awaitRenderPipeline(page);
      await page.mouse.click(box.x + box.width * 0.7, box.y + box.height * 0.7);
      await expectPassbandProbeReady(page, 1);
      await check();
      box = await awaitRenderPipeline(page);
      const beforeDrag = commands.filter(cmd => cmd.name === 'set_freq').length;
      await page.mouse.move(box.x + box.width * 0.7, box.y + box.height * 0.7);
      await page.mouse.down();
      try {
        await page.mouse.move(box.x + box.width * 0.4, box.y + box.height * 0.7, { steps: 6 });
      } finally {
        await page.mouse.up();
      }
      await expect.poll(() => commands.filter(cmd => cmd.name === 'set_freq').length).toBeGreaterThan(beforeDrag);
      await check();
      await expectPassbandProbeReady(page, 1);
    });
  });
}

test('IC-7610: preset FIX zoom keeps the negotiated subscription and radio window', async ({ page }, info) => {
  const port = journeyPort(18944);
  const evidence = info.outputPath('radio.jsonl');
  const server = await startJourneyServer(port, 14_250_000,
    ['--model', 'IC-7610', '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
  const watch = watchPanoramaErrors(page);
  const frames = watchScopeFrames(page);
  const { commands, subscriptions } = watchCropRequests(page);
  try {
    await installSampler(page);
    await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
    await settlePassband(page, port);
    await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
    await expect.poll(() => frames.at(-1)?.view[1]! - frames.at(-1)?.view[0]!).toBe(50_000);
    await clickPanorama(page, page.getByTestId('scope-zoom-band').first());
    const preset = subscriptions.at(-1)!.view;
    expect('startHz' in preset).toBe(true);
    if (!('startHz' in preset)) throw new Error('Preset did not request absolute bounds');
    await expect.poll(() => frames.at(-1)?.view).toEqual([preset.startHz, preset.endHz]);
    await expect(page.getByRole('radio', { name: 'FIX', exact: true }).first()).toBeChecked();
    await expectPassbandProbeReady(page, 1);
    const writesBefore = (await scopeWriteReceipts(evidence)).length;
    const requestsBefore = subscriptions.length;
    const fromT = await page.evaluate(() => performance.now());
    await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
    await expect.poll(() => page.evaluate(() => window.passbandSamples.at(-1)?.gates)).toMatchObject({
      viewStartHz: 14_162_500, viewEndHz: 14_337_500,
    });
    const plot = page.locator('.spectrum-area');
    const box = (await plot.boundingBox())!;
    const width = await plot.evaluate(el => el.clientWidth);
    const start = commands.length;
    await page.mouse.move(box.x + box.width * 0.8, box.y + box.height * 0.6);
    await page.mouse.wheel(-50, 0);
    await expect.poll(() => page.evaluate(() => window.passbandSamples.at(-1)?.gates?.viewStartHz))
      .toBeCloseTo(14_162_500 - 50 * 175_000 / width, 3);
    await expectPassbandProbeReady(page, 1);
    await observePanorama(page, 1500);
    const after = (await page.evaluate(() => window.passbandSamples.at(-1)?.gates))!;
    expect(after.viewStartHz).toBeCloseTo(14_162_500 - 50 * 175_000 / width, 3);
    expect(after.viewEndHz - after.viewStartHz).toBeCloseTo(175_000, 3);
    expect(after.freqHz).toBe(14_250_000);
    expect(commands.slice(start)).toEqual([]);
    expect(subscriptions.length).toBe(requestsBefore);
    expect((await scopeWriteReceipts(evidence)).length).toBe(writesBefore);
    await expect(page.getByRole('radio', { name: 'FIX', exact: true }).first()).toBeChecked();
    expect(frames.at(-1)?.view).toEqual([preset.startHz, preset.endHz]);
    const trace = await readPassbandTrace(page);
    const toT = await page.evaluate(() => performance.now());
    await checkPassbandWithFailureDump(info, trace, fromT, toT, gaps => {
      expect(gaps.every(gap => gap.frames <= 1)).toBe(true);
    });
    expectPanoramaSettled(watch);
  } finally { await server.kill(); }
});

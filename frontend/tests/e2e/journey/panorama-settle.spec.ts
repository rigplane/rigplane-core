import { createReadStream } from 'node:fs';
import { unlink, writeFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { parseCurrentScopeFrame, parseScopeGranted } from '../../../src/lib/runtime/scope-frame';
import type { ScopeGranted, ScopeSubscription } from '../../../src/lib/runtime/scope-view';
import type { RadioIntent } from '../../../src/lib/runtime/commands/radio-intents';
import type { WsCommand, WsIncoming } from '../../../src/lib/types/protocol';
import { installSampler, stopSampler, expectPassbandProbeReady, readPassbandDiagnostics, readPassbandFailureDiagnostics } from './panorama-passband-probe';
import { awaitRenderPipeline, clickPanorama, expectPanoramaFrequency, installPanoramaWorkProbe, observePanorama, openPanorama, staticAxisRedraws } from './panorama-ready';
import { journeyPort, startJourneyServer } from './server-process';
import { parseScopeWriteReceipt } from './panorama-receipt';
import { expectPanoramaSettled, watchPanoramaErrors, watchRadioFrequency } from './panorama-guards';
import { tuningBurstProblems } from './tuning-burst';

// Every test starts its own server and page, so `--shard` may cut inside this
// file. The config keeps workers: 1, so nothing runs concurrently.
test.describe.configure({ mode: 'parallel' });

// The tune command's parameters as the producer declares them.
type SetFreqParams = Extract<RadioIntent, { name: 'set_freq' }>['params'];

for (const [index, [model, zoomMode]] of ([['IC-705', 0], ['IC-7300', 0], ['IC-7610', 1]] as const).entries()) {
  for (const zoom of [false, true, 'span'] as const) {
    test(`${model}: ${zoom === 'span' ? 'span arrows and keyboard' : zoom ? 'zoom then drag' : 'one drag'} settles subscriptions and WebKit renderer work`, async ({ page }, info) => {
      // MOR-6239: about 18 s of this row are fixed observation windows, so a 2x
      // slower host reaches the 60 s default. Checks have their own limits (the
      // first paint too, below); the whole-test cap only ends a stuck run.
      test.setTimeout(120_000);
      const evidence = info.outputPath('radio.jsonl');
      const port = journeyPort(Number(process.env.PANORAMA_PORT ?? 18845) + index);
      const server = await startJourneyServer(port, 14_250_000,
        ['--model', model, '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
      try {
        const sent: Array<ScopeSubscription & { type: string }> = [];
        const grants: ScopeGranted[] = [];
        const frames: Array<{ view: number[]; coverage: number[]; pixels: boolean; seq: number; receivedAt: number;
          source: string; sourceId: string; deviceId?: string; receiver: number | null; epoch: number; sentAtMs: number | null }> = [];
        const watch = watchPanoramaErrors(page);
        const errors = watch.pageErrors;
        const commands: WsCommand[] = [];
        const replies: Array<Extract<WsIncoming, { type: 'response' }>> = [];
        const managedTransmitErrors: Array<{ atMs: number; path: string; status: number;
          code: string | number | null; body: 'pending' | 'read' | 'unreadable' }> = [];
        page.on('response', response => { if (response.status() >= 400) console.log('HTTP', response.status(), new URL(response.url()).pathname); });
        page.on('response', async response => {
          const path = new URL(response.url()).pathname;
          if (!(path === '/api/v1/managed-transmit' || path.startsWith('/api/v1/managed-transmit/'))
            || (response.status() >= 200 && response.status() < 300)) return;
          const entry: typeof managedTransmitErrors[number] = {
            atMs: performance.now(), path, status: response.status(), code: null, body: 'pending',
          };
          managedTransmitErrors.push(entry);
          if (managedTransmitErrors.length > 100) managedTransmitErrors.shift();
          try {
            const body = await response.json() as { code?: unknown; error?: unknown };
            const code = body?.code ?? (typeof body?.error === 'object' && body.error !== null
              ? (body.error as { code?: unknown }).code : body?.error);
            entry.code = typeof code === 'string' ? code.slice(0, 200) : typeof code === 'number' ? code : null;
            entry.body = 'read';
          } catch {
            entry.body = 'unreadable';
          }
        });
        page.on('websocket', socket => {
          if (new URL(socket.url()).pathname === '/api/v1/ws') {
            socket.on('framesent', ({ payload }) => {
              if (typeof payload === 'string') {
                const command = JSON.parse(payload) as WsCommand;
                if (command.type === 'cmd') commands.push(command);
              }
            });
            socket.on('framereceived', ({ payload }) => {
              if (typeof payload === 'string') {
                const reply = JSON.parse(payload) as WsIncoming;
                if (reply.type === 'response') replies.push(reply);
              }
            });
          }
          if (!socket.url().endsWith('/api/v1/scope')) return;
          socket.on('framesent', ({ payload }) => {
            if (typeof payload === 'string') {
              const message = JSON.parse(payload) as ScopeSubscription & { type: string };
              if (message.type === 'subscribe') sent.push(message);
            }
          });
          socket.on('framereceived', ({ payload }) => {
            if (typeof payload === 'string') {
              const grant = parseScopeGranted(JSON.parse(payload));
              if (grant) grants.push(grant);
              else console.log('scope-control', payload);
            } else {
              const buffer = Uint8Array.from(payload).buffer;
              const parsed = parseCurrentScopeFrame(buffer, { source: 'radio', sourceId: 'radio', epoch: 0 });
              if (parsed.ok) frames.push({ view: [parsed.frame.viewStartHz, parsed.frame.viewEndHz],
                coverage: [parsed.frame.coverageStartHz, parsed.frame.coverageEndHz],
                source: parsed.frame.source, sourceId: parsed.frame.sourceId, deviceId: parsed.frame.deviceId,
                receiver: parsed.frame.receiver, epoch: parsed.frame.epoch, sentAtMs: parsed.frame.sentAtMs,
                pixels: parsed.frame.pixels?.some(value => value > 0) === true, seq: parsed.frame.seq, receivedAt: performance.now() });
            }
          });
        });
        await installPanoramaWorkProbe(page);
        const work = () => page.evaluate(() => ({ ...window.panoramaWork }));
        const writes = async () => {
          let contents = '';
          for await (const chunk of createReadStream(evidence, { encoding: 'utf8' })) contents += chunk;
          return contents.trim().split('\n').filter(Boolean).map(
            parseScopeWriteReceipt);
        };
        await installSampler(page);
        // MOR-6239: the 60 s cap used to bound the first paint by accident, so
        // under 120 s it keeps a bound of its own.
        await test.step('open the page and paint the first panorama', () =>
          openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`), { timeout: 40_000 });
        await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(10);
        const area = page.locator('.spectrum-area').first();
        const marker = page.locator('.waterfall-content .tune-line');
        if (zoom === true) {
          // The zoom keys are in the panorama corner, not in MORE: opening MORE would put its backdrop over them.
          await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
          await expect.poll(() => frames.at(-1)?.view).toEqual([14_225_000, 14_275_000]);
          // MOR-4387: zoom keeps follow mode with the zoomed width — the
          // VFO marker survives and later tuning still follows.
          await expect.poll(() => sent.at(-1)?.view).toEqual({ follow: 'vfo', spanHz: 50_000 });
          await expect(marker).toBeVisible();
        }
        // MOR-4387: zoom no longer pins a fixed window, so the FIX-mode span
        // variant enters FIX through the explicit scope-mode control instead;
        // the fixed edges hold the same 100 kHz the follow default granted.
        if (zoom === 'span' && zoomMode === 1) {
          await clickPanorama(page, page.getByRole('radio', { name: 'FIX' }).first());
          await expect.poll(async () => (await writes()).filter(receipt => receipt.sub === 0x14).at(-1)?.data[1]).toBe(1);
          await expect.poll(() => frames.at(-1)?.view).toEqual([14_200_000, 14_300_000]);
        }
        await awaitRenderPipeline(page);
        const box = await area.boundingBox(); expect(box).not.toBeNull();
        const before = { subscriptions: sent.length, writes: (await writes()).length, work: await work() };
        const commandsBeforeGesture = commands.length;
        const controlDiagnostics = () => {
          const gestureCommands = commands.slice(commandsBeforeGesture);
          const ids = new Set(gestureCommands.map(command => command.id));
          return { commandCount: gestureCommands.length, commands: gestureCommands.slice(-100),
            replies: replies.filter(reply => ids.has(reply.id)).slice(-100) };
        };
        if (zoom === 'span') {
          if (zoomMode === 1) {
            // MOR-4392 round 2 (coordinator ruling 2026-11-10): in FIX the
            // window is the radio's fixed window and SPAN is a CENTER-mode
            // setting — the keys render DISABLED and stepping writes nothing
            // to the radio (no mode flip, no span write); the frames stay the
            // fixed window. (No grant-shape assertion here: on this branch
            // alone the hub keeps the stale follow grant; the 4385-resolved
            // spec asserts the clipped grant.)
            const fixed = [14_200_000, 14_300_000];
            const spanValue = page.getByTestId('scope-span-value').first();
            await expect(spanValue).toHaveText('±50k');
            for (const name of ['Decrease scope span', 'Increase scope span']) {
              await expect(page.getByRole('button', { name, exact: true }).first()).toBeDisabled();
            }
            const receiptsBefore = await writes();
            await page.keyboard.press('[');
            await page.keyboard.press(']');
            await observePanorama(page, 1000);
            const receiptsAfter = await writes();
            expect(receiptsAfter.length).toBe(receiptsBefore.length);
            const scopeWrites = (list: typeof receiptsAfter) =>
              list.filter(receipt => receipt.sub === 0x14 || receipt.sub === 0x15);
            expect(scopeWrites(receiptsAfter)).toEqual(scopeWrites(receiptsBefore));
            await expect(spanValue).toHaveText('±50k');
            await expect.poll(() => frames.at(-1)?.view).toEqual(fixed);
          } else {
          // MOR-4385: span choices are real view widths (twice the Icom
          // ±half-width preset), so the steps read like the radio's own
          // span table and each 0x15 write lands on the width/2 preset.
          const widths = [50000, 100000, 200000];
          await expect(page.getByTestId('scope-span-value').first()).toHaveText('±50k');
          for (const [step, action] of ['Decrease scope span', 'Increase scope span', ']'].entries()) {
            const width = widths[step]!;
            const mark = frames.length;
            if (action === ']') await page.keyboard.press(action);
            else await clickPanorama(page, page.getByRole('button', { name: action, exact: true }).first());
            const bounds = [14_250_000 - width / 2, 14_250_000 + width / 2];
            await expect.poll(() => grants.at(-1)?.view).toEqual({ startHz: bounds[0], endHz: bounds[1] });
            await expect.poll(() => frames.slice(mark).some(frame => frame.pixels && frame.view.every((hz, i) => hz === bounds[i])
              && frame.coverage.every((hz, i) => hz === bounds[i]))).toBe(true);
            await expect(page.getByTestId('scope-span-value').first()).toHaveText(`±${width / 2000}k`);
            expect((await writes()).filter(receipt => receipt.sub === 0x15).at(-1)?.span).toBe(width / 2);
          }
          }
        } else {
        await page.mouse.move(box!.x + box!.width * (zoom ? 0.9 : 0.6), box!.y + box!.height * 0.3);
        await page.mouse.down();
        await page.mouse.move(box!.x + box!.width * (zoom ? 0.1 : 0.45), box!.y + box!.height * 0.3, { steps: 5 });
        await page.mouse.up();
        }
        const finalHz = zoom === 'span' ? 14_250_000 : zoom ? 14_290_000 : 14_265_000;
        try {
          await expect.poll(async () => (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json())
            .toMatchObject({ main: { freqHz: finalHz } });
        } catch (error) {
          const control = controlDiagnostics();
          const diagnostic = `\nControl commands: ${JSON.stringify(control.commands)}\nControl replies: ${JSON.stringify(control.replies)}`;
          if (error instanceof Error) {
            error.message += diagnostic;
            if (error.stack) error.stack += diagnostic;
          }
          throw error;
        }
        await expectPanoramaFrequency(page, finalHz);
        try {
          await expect(page.locator('.spectrum-panel').first())
            .toHaveAttribute('data-passband-state', 'current', { timeout: 15_000 });
        } catch (error) {
          const dump = {
            model, zoom, finalHz, atMs: performance.now(),
            control: controlDiagnostics(),
            subscriptions: sent.slice(-20), grants: grants.slice(-20), frames: frames.slice(-100),
            managedTransmitErrors: managedTransmitErrors.slice(-100),
            passband: await readPassbandFailureDiagnostics(page).catch(() => ({ unavailable: true })),
          };
          const diagnostic = `\nPassband current failure: ${JSON.stringify(dump)}`;
          console.log(diagnostic);
          if (error instanceof Error) {
            error.message += diagnostic;
            if (error.stack) error.stack += diagnostic;
          }
          try {
            await info.attach('passband-current-failure', {
              body: JSON.stringify(dump, null, 2), contentType: 'application/json',
            });
          } catch {
            console.warn('Could not attach passband-current-failure; diagnostics printed above');
          }
          throw error;
        }
        await expectPassbandProbeReady(page, zoom === 'span' ? zoomMode : 0);
        await stopSampler(page);
        // Observation windows, not synchronization delays: 10 s after the
        // gesture has settled, with the final 5 s isolated from
        // gesture/acknowledgement work.
        await observePanorama(page, 5000);
        const quietStart = { atMs: performance.now(), subscriptions: sent.length, writes: (await writes()).length, commands: commands.length, frames: frames.length, work: await work() };
        await observePanorama(page, 5000);
        const quietEnd = { subscriptions: sent.length, writes: (await writes()).length, commands: commands.length, frames: frames.length,
          lastFrameAgeMs: performance.now() - (frames.at(-1)?.receivedAt ?? 0), work: await work() };
        await expect.poll(async () => (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json()).toMatchObject({ main: { freqHz: finalHz } });
        await expectPanoramaFrequency(page, finalHz);
        // MOR-4387: a zoomed view follows the VFO (span preserved); only a
        // preset pin may hold a fixed window. MOR-4392 round 2: the FIX span
        // variant never steps (keys disabled) so the window stays the fixed
        // edges. MOR-4385: the CTR span variant ends at the 200 kHz width.
        const view = zoom === 'span'
          ? (zoomMode === 1 ? [14_200_000, 14_300_000] : [14_150_000, 14_350_000])
          : zoom ? [finalHz - 25_000, finalHz + 25_000] : [finalHz - 50_000, finalHz + 50_000];
        if (zoom === true) await expect(marker).toBeVisible();
        const live = frames.slice(quietStart.frames, quietEnd.frames);
        expect.soft(live.length).toBeGreaterThan(10);
        expect.soft((live[0]?.receivedAt ?? Infinity) - quietStart.atMs).toBeLessThan(1000);
        expect.soft(quietEnd.lastFrameAgeMs).toBeLessThan(1000);
        let largestGap = -Infinity;
        let gapFrames: typeof live = [];
        for (let i = 1; i < live.length; i++) {
          const gap = live[i].receivedAt - live[i - 1].receivedAt;
          if (!Number.isNaN(largestGap) && (Number.isNaN(gap) || gap > largestGap)) {
            largestGap = gap;
            gapFrames = [live[i - 1], live[i]];
          }
        }
        expect.soft(live.at(-1)?.seq ?? 0).toBeGreaterThan(live[0]?.seq ?? 0);
        expect.soft(live.every(frame => frame.pixels && frame.view.every((hz, i) => hz === view[i])
          && frame.coverage.every((hz, i) => hz === view[i]))).toBe(true);
        await expect.soft(area.locator('.scope-hatch')).toHaveCount(0);
        expect.soft(quietEnd.work.labels[0]).toBe((view[0] / 1e6).toFixed(3));
        expect.soft(quietEnd.work.labels.at(-1)).toBe((view[1] / 1e6).toFixed(3));
        expect.soft(quietEnd.work.draw - quietStart.work.draw).toBeGreaterThan(0);
        // MOR-4387: zoom stays in follow (CENTER) — it must not write FIX
        // mode to the radio in either variant.
        if (zoom === true) expect.soft((await writes()).filter(receipt => receipt.sub === 0x14 && receipt.data.length === 2).at(-1)?.data[1] ?? 0).toBe(0);
        await writeFile(evidence.replace('.jsonl', '.pause'), 'pause');
        await expect.poll(() => performance.now() - (frames.at(-1)?.receivedAt ?? performance.now()))
          .toBeGreaterThanOrEqual(2000);
        await awaitRenderPipeline(page);
        const idleStart = await work();
        const idleFrames = frames.length;
        await observePanorama(page, 5000);
        const idleEnd = await work();
        expect.soft(frames.length).toBe(idleFrames);
        const timing = { largestGap, idleRafMs: idleEnd.rafMs - idleStart.rafMs };
        const report = { model, before, quietStart, quietEnd, idleStart, idleEnd, sent, grants, frames,
          writes: await writes(), commands, errors, ...timing, gapFrames };
        await writeFile(info.outputPath('measurement.json'), JSON.stringify(report, null, 2));
        await info.attach('panorama-settle-performance', {
          body: JSON.stringify(timing), contentType: 'application/json',
        });
        console.log(JSON.stringify({ model, before, quietStart, quietEnd, idleStart, idleEnd, errors },
          // The attribution log stays in measurement.json; the console gets the counters.
          (_key, value: unknown) => _key === 'events' ? undefined : value));
        expect.soft(quietEnd.subscriptions - quietStart.subscriptions).toBe(0);
        expect.soft(before.work.draw).toBeGreaterThan(0);
        expect.soft(sent.every(request => 'follow' in request.view)).toBe(true);
        if (zoom !== 'span') expect.soft(commands.filter(command => command.name === 'set_freq').length).toBeGreaterThan(0);
        expect.soft(commands.filter(command => command.name === 'set_scope_span')).toHaveLength(0);
        expect.soft(quietEnd.writes - quietStart.writes).toBe(0);
        expect.soft(commands.slice(quietStart.commands).filter(command => command.name === 'set_freq')).toHaveLength(0);
        expect.soft(quietEnd.subscriptions - before.subscriptions).toBeLessThanOrEqual(8);
        expect.soft(quietEnd.work.texture - quietStart.work.texture).toBe(0);
        // MOR-5192: an idle page repaints no cached text. The one legitimate
        // cause inside the quiet window is the product's own reaction to a
        // frame gap past SCOPE_FRAME_SILENCE_MS (500 ms, common on a starved
        // runner): it suspends the passband tuple as `frame-unavailable` and
        // restores it on the next frame, and each transition changes a static
        // key of the spectrum renderer (tuneHz /
        // showTuneIndicator), i.e. repaints the frequency axis once. Every
        // paint is attributed to a recorded transition (the probe logs both in
        // execution order): none may be unexplained, and the total must be
        // exactly one axis redraw per suspension and per restore — a redraw
        // for any other reason (a stray retune, a resize, a stale tuple) still
        // fails here as it did when the expected value was a bare 0.
        const quietRedraws = staticAxisRedraws(quietStart.work, quietEnd.work);
        expect.soft(quietRedraws.unexplained, `static-axis redraws no data-passband-state suspension or restore explains `
          + `(${quietRedraws.summary}): ${JSON.stringify(quietRedraws.unexplained)}`).toEqual([]);
        expect.soft(quietEnd.work.static - quietStart.work.static,
          `paints must equal what the recorded suspensions explain (${quietRedraws.summary})`).toBe(quietRedraws.explained);
        expect.soft(quietEnd.work.raf - quietStart.work.raf).toBeLessThanOrEqual(3 * (quietEnd.frames - quietStart.frames) + 8);
        expect.soft(idleEnd.raf - idleStart.raf).toBeLessThanOrEqual(4);
        expect.soft(idleEnd.draw - idleStart.draw).toBe(0);
        expect.soft(idleEnd.static - idleStart.static).toBe(0);
        // MOR-4392: no page error and no Svelte effect-depth loop anywhere
        // in the scenario (shared panorama guard).
        expectPanoramaSettled(watch);
      } finally {
        await server.kill();
      }
    });
  }
}

// ── MOR-4387: the view follows the VFO unless explicitly pinned ──
// (a) click-tune burst + arrow tuning keeps the marker in view and the
//     follow subscription quiet; (b) zoom + arrow tuning keeps the marker,
//     the zoomed width, and emits no scope re-negotiation per step;
// (c) a band preset stays pinned while the VFO is inside and returns to
//     follow once the confirmed VFO leaves the pinned window.
for (const [index, model] of ['IC-705', 'IC-7300'].entries()) {
  test(`${model}: MOR-4387 click-tune burst then arrow tuning keeps the VFO marker in view`, async ({ page }, info) => {
    const port = journeyPort(18860 + index);
    const server = await startJourneyServer(port, 14_250_000,
      ['--model', model, '--evidence', info.outputPath('radio.jsonl')], 'tests/e2e/panorama_web_server.py');
    const wsCommands: WsCommand[] = [];
    const watch = watchPanoramaErrors(page);
    const expectRadioAt = watchRadioFrequency(page, port);
    try {
      const state = { sent: 0, frames: 0 };
      page.on('websocket', socket => {
        if (new URL(socket.url()).pathname === '/api/v1/ws') socket.on('framesent', ({ payload }) => {
          if (typeof payload === 'string') {
            const command = JSON.parse(payload) as WsCommand;
            if (command.type === 'cmd') wsCommands.push(command);
          }
        });
        if (!socket.url().endsWith('/api/v1/scope')) return;
        socket.on('framesent', ({ payload }) => {
          if (typeof payload === 'string' && (JSON.parse(payload) as { type: string }).type === 'subscribe') state.sent += 1;
        });
        socket.on('framereceived', ({ payload }) => { if (typeof payload !== 'string') state.frames += 1; });
      });
      await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
      const marker = page.locator('.waterfall-content .tune-line');
      await expect(marker).toBeVisible({ timeout: 30_000 });
      await expect.poll(() => state.frames, { timeout: 30_000 }).toBeGreaterThan(10);
      const area = page.locator('.spectrum-area').first();
      const box = await area.boundingBox();
      expect(box).not.toBeNull();
      for (const fraction of [0.62, 0.72, 0.42]) {
        await page.mouse.click(box!.x + box!.width * fraction, box!.y + box!.height * 0.3);
        await expect(marker).toBeVisible();
      }
      const radioState = async () => (await (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json()) as { main?: { freqHz?: number } };
      // Each click maps against the viewport visible at click time, and the
      // view is still gliding after the earlier clicks, so the third target
      // depends on timing and can be 14.250 itself (measured: 14.246 on an
      // idle host, 14.252 on a slower one). "The frequency is no longer
      // 14.250" is therefore not proof that the clicks tuned. The proof is
      // the three retunes themselves and the radio sitting on the last one.
      const clickTunes = () => wsCommands.filter(command => command.name === 'set_freq')
        .map(command => (command.params as SetFreqParams).freq);
      await expect.poll(() => clickTunes().length, { timeout: 10_000 }).toBe(3);
      await expect.poll(radioState, { timeout: 10_000 }).toMatchObject({ main: { freqHz: clickTunes().at(-1) } });
      // Captured before the arrows: clickTunes() lists every set_freq, the arrow writes included.
      const clickedHz = clickTunes().at(-1)!;
      const sentBefore = state.sent;
      const commandsBeforeArrows = wsCommands.length;
      // The 150 ms input cadence must overlap delayed readbacks.
      for (let i = 0; i < 12; i++) {
        await page.keyboard.press('ArrowRight', { delay: 150 });
      }
      const arrowSteps = () => wsCommands.slice(commandsBeforeArrows)
        .filter(command => command.name === 'set_freq')
        .map(command => (command.params as SetFreqParams).freq);
      // MOR-5192: assert the accumulator's contract, not its write count. A
      // key that arrives before the paced flush coalesces into the next write
      // (tuning-accumulator.ts scheduleFlush), so on a starved host 12 presses
      // left as few as 11 writes (CI run 46901856593 sent 14.277, 14.279,
      // 14.280 … 14.288 MHz: steps 2 and 3 as one write) while the radio
      // still landed on clicked + 12 kHz. The proof is the contract: every
      // write steps up by a positive whole multiple of the 1 kHz tuning step,
      // the steps sum to exactly +12 kHz from the clicked frequency, the last
      // write is clicked + 12 kHz, and 12 presses never leave more than 12
      // writes. A lost step (sum < 12 kHz) or a stray one still fails.
      await expectRadioAt(clickedHz + 12_000, 15_000);
      expect(tuningBurstProblems(arrowSteps(), clickedHz), 'tuning accumulator contract').toEqual([]);
      await expectPanoramaFrequency(page, clickedHz + 12_000);
      await expect(marker).toBeVisible();
      expect(state.sent - sentBefore).toBe(0);
      expectPanoramaSettled(watch);
    } finally {
      await writeFile(info.outputPath('commands.json'), JSON.stringify(wsCommands)).catch(() => {});
      await server.kill();
    }
  });

  // Owner rule (no weakened tests — tests check what the user sees): 12
  // paced ArrowRight presses land the VFO exactly +12 kHz from the settled
  // frequency the last click tuned to. Each click is proved against the
  // viewport visible at click time (the rendered subscription bounds), so a
  // later click mapping against the moved viewport cannot hide behind a
  // hard-coded frequency. (MOR-4393: fixed on codex/mor-4393-tuning-steps —
  // the MOR-1864 accumulator continues a burst on echoes of its own sends,
  // so readback latency no longer loses steps. Green only on a stack with
  // that fix; on this branch alone the +12 kHz assertion still fails.)
  test(`${model}: MOR-4393 click-tune burst then 12 arrows lands +12 kHz from the clicked frequency`, async ({ page }, info) => {
    const port = journeyPort(18890 + index);
    const server = await startJourneyServer(port, 14_250_000,
      ['--model', model, '--response-delay', '0.3', '--evidence', info.outputPath('radio.jsonl')], 'tests/e2e/panorama_web_server.py');
    const expectRadioAt = watchRadioFrequency(page, port);
    try {
      const frames = { count: 0 };
      page.on('websocket', socket => {
        if (!socket.url().endsWith('/api/v1/scope')) return;
        socket.on('framereceived', ({ payload }) => { if (typeof payload !== 'string') frames.count += 1; });
      });
      await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
      await expect.poll(() => frames.count, { timeout: 30_000 }).toBeGreaterThan(10);
      const radioState = async () => (await (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json()) as { main?: { freqHz?: number } };
      const panel = page.locator('.spectrum-panel').first();
      await expect.poll(async () => panel.getAttribute('data-scope-subscription')).not.toBeNull();
      const area = page.locator('.spectrum-area').first();
      const box = await area.boundingBox();
      expect(box).not.toBeNull();
      // Click-to-tune snaps to the 1 kHz tuning step (SpectrumPanel
      // snapFrequency over getTuningStep); the follow viewport is the
      // confirmed VFO ± span/2 (MOR-4387: the view follows the VFO).
      for (const fraction of [0.62, 0.72, 0.42]) {
        const subscription = JSON.parse((await panel.getAttribute('data-scope-subscription'))!) as
          { view: { follow: 'vfo'; spanHz: number } | { startHz: number; endHz: number } };
        const centerHz = (await radioState()).main!.freqHz!;
        const bounds = 'follow' in subscription.view
          ? [centerHz - subscription.view.spanHz / 2, centerHz + subscription.view.spanHz / 2]
          : [subscription.view.startHz, subscription.view.endHz];
        // Readback may lead the animated viewport. The exact-coordinate
        // oracle below applies only after that displayed window settles.
        await expect.poll(async () => readPassbandDiagnostics(await panel.getAttribute('data-passband-gates')))
          .toMatchObject({ viewStartHz: bounds[0], viewEndHz: bounds[1] });
        const expectedHz = Math.round((bounds[0]! + fraction * (bounds[1]! - bounds[0]!)) / 1000) * 1000;
        await page.mouse.click(box!.x + box!.width * fraction, box!.y + box!.height * 0.3);
        await expect.poll(async () => (await radioState()).main?.freqHz, { timeout: 10_000 }).toBe(expectedHz);
      }
      const clickedHz = (await radioState()).main!.freqHz!;
      await expectPanoramaFrequency(page, clickedHz);
      for (let i = 0; i < 12; i++) {
        await page.keyboard.press('ArrowRight', { delay: 150 });
      }
      await expectRadioAt(clickedHz + 12_000);
      await expectPanoramaFrequency(page, clickedHz + 12_000);
    } finally {
      await server.kill();
    }
  });

  test(`${model}: MOR-4387 zoom keeps follow and survives arrow tuning`, async ({ page }, info) => {
    const port = journeyPort(18870 + index);
    const server = await startJourneyServer(port, 14_250_000,
      ['--model', model, '--evidence', info.outputPath('radio.jsonl')], 'tests/e2e/panorama_web_server.py');
    const watch = watchPanoramaErrors(page);
    const expectRadioAt = watchRadioFrequency(page, port);
    try {
      const sent: Array<ScopeSubscription & { type: string }> = [];
      const frames = { count: 0 };
      page.on('websocket', socket => {
        if (!socket.url().endsWith('/api/v1/scope')) return;
        socket.on('framesent', ({ payload }) => {
          if (typeof payload === 'string' && (JSON.parse(payload) as { type: string }).type === 'subscribe') {
            sent.push(JSON.parse(payload));
          }
        });
        socket.on('framereceived', ({ payload }) => { if (typeof payload !== 'string') frames.count += 1; });
      });
      await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
      const marker = page.locator('.waterfall-content .tune-line');
      await expect(marker).toBeVisible({ timeout: 30_000 });
      await expect.poll(() => frames.count, { timeout: 30_000 }).toBeGreaterThan(10);
      // The zoom keys are in the panorama corner, not in MORE: opening MORE would put its backdrop over them.
      await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
      await expect.poll(() => sent.at(-1)?.view).toEqual({ follow: 'vfo', spanHz: 50_000 });
      await expect(marker).toBeVisible();
      const sentBefore = sent.length;
      for (let i = 0; i < 40; i++) await page.keyboard.press('ArrowRight');
      await expectRadioAt(14_290_000);
      await expectPanoramaFrequency(page, 14_290_000);
      await expect(marker).toBeVisible();
      expect(sent.filter(request => 'follow' in request.view)).toHaveLength(sent.length);
      expect(sent.length - sentBefore).toBe(0);
      expectPanoramaSettled(watch);
    } finally {
      await server.kill();
    }
  });

  test(`${model}: MOR-4387 band preset stays pinned inside and returns to follow beyond`, async ({ page }, info) => {
    const port = journeyPort(18880 + index);
    const server = await startJourneyServer(port, 14_250_000,
      ['--model', model, '--evidence', info.outputPath('radio.jsonl')], 'tests/e2e/panorama_web_server.py');
    const watch = watchPanoramaErrors(page);
    try {
      const sent: Array<ScopeSubscription & { type: string }> = [];
      const frames = { count: 0 };
      page.on('websocket', socket => {
        if (!socket.url().endsWith('/api/v1/scope')) return;
        socket.on('framesent', ({ payload }) => {
          if (typeof payload === 'string' && (JSON.parse(payload) as { type: string }).type === 'subscribe') {
            sent.push(JSON.parse(payload));
          }
        });
        socket.on('framereceived', ({ payload }) => { if (typeof payload !== 'string') frames.count += 1; });
      });
      await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
      const marker = page.locator('.waterfall-content .tune-line');
      await expect(marker).toBeVisible({ timeout: 30_000 });
      await expect.poll(() => frames.count, { timeout: 30_000 }).toBeGreaterThan(10);
      await clickPanorama(page, page.getByTestId('scope-zoom-band').first());
      await expect.poll(() => sent.at(-1)?.view).toEqual({ startHz: 14_000_000, endHz: 14_350_000 });
      // From the 1 kHz SSB step up to 100 kHz: 5, 9, 10, 12.5, 25, 100.
      for (let i = 0; i < 6; i++) await clickPanorama(page, page.getByRole('button', { name: 'Increase tuning step' }).first());
      await expect(page.getByTestId('toolbar-row-step').first()).toContainText('100kHz');
      await expect.poll(() => sent.at(-1)?.view).toEqual({ startHz: 14_000_000, endHz: 14_350_000 });
      for (let i = 0; i < 4; i++) await page.keyboard.press('ArrowRight');
      await expect.poll(async () => (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json())
        .toMatchObject({ main: { freqHz: 14_650_000 } });
      await expect.poll(() => sent.at(-1)?.view).toEqual({ follow: 'vfo', spanHz: 100_000 });
      await expect(marker).toBeVisible();
      expectPanoramaSettled(watch);
    } finally {
      await server.kill();
    }
  });
}

// MOR-5192: the radio must end where the drag aimed even when scope frames pause
// mid-drag. Cut short, the drag would stop after the second move, at 14_266_000.
test('IC-705: a drag continues through a short scope frame gap', async ({ page }, info) => {
  const evidence = info.outputPath('radio.jsonl');
  const pause = evidence.replace('.jsonl', '.pause');
  const port = journeyPort(18856);
  const server = await startJourneyServer(port, 14_250_000,
    ['--model', 'IC-705', '--evidence', evidence], 'tests/e2e/panorama_web_server.py');
  try {
    const watch = watchPanoramaErrors(page);
    await openPanorama(page, `http://127.0.0.1:${port}/?ui=v2`);
    // The zoom keys are in the panorama corner, not in MORE: opening MORE would put its backdrop over them.
    await clickPanorama(page, page.getByTestId('scope-zoom-in').first());
    await expect(page.locator('.spectrum-panel').first()).toContainText('14.275');
    await awaitRenderPipeline(page);
    const box = (await page.locator('.spectrum-area').first().boundingBox())!;
    const at = (part: number) => page.mouse.move(box.x + box.width * part, box.y + box.height * 0.3);
    await at(0.9);
    await page.mouse.down();
    await at(0.74);
    await at(0.58);
    const waiting = page.locator('.scope-waiting-dot');
    await writeFile(pause, 'pause');
    await waiting.waitFor({ state: 'visible' });
    // One move only: the panel holds its picture for 3 s, then drops the drag.
    await at(0.1);
    await unlink(pause);
    await waiting.waitFor({ state: 'hidden' });
    await page.mouse.up();
    await expect.poll(async () => (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json())
      .toMatchObject({ main: { freqHz: 14_290_000 } });
    expectPanoramaSettled(watch);
  } finally {
    await server.kill();
  }
});

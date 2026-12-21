/**
 * MOR-5985 live centre-panorama captures: the real SpectrumPanel in its
 * audio_fft (AF) view against the journey fake with seeded PCM.
 *
 * On the build host, from the repository root:
 *   python scripts/bench/audio_capture_pcm.py ~/work/cap5985/pcm
 *   cd frontend && npm ci && npm run build
 *   RP_CAPTURE_DIR=~/work/cap5985/out/after/live RP_CAPTURE_PCM_DIR=~/work/cap5985/pcm \
 *     npx playwright test -c ./playwright.journey.config.ts audio-centre-captures
 *
 * Skipped unless RP_CAPTURE_DIR and RP_CAPTURE_PCM_DIR are set. Same PCM for
 * both revisions. Each case screenshots the `.spectrum-panel` element
 * (spectrum + waterfall) after ~5 s of frames and writes a JSON receipt.
 */
import { mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';
import { parseCurrentScopeFrame, type ScopeFrame } from '../../../src/lib/runtime/scope-frame';
import { journeyPort, startJourneyServer } from './server-process';

const CASES = [
  { name: 'cw-500', mode: 'CW', width: 500, pitch: 600 },
  { name: 'cw-50', mode: 'CW', width: 50, pitch: 600 },
  { name: 'usb-2700', mode: 'USB', width: 2700, pitch: 600 },
] as const;

async function installWsLog(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const win = window as Window & { __WS_OPENED__?: string[]; __WS_CLOSED__?: string[] };
    win.__WS_OPENED__ = [];
    win.__WS_CLOSED__ = [];
    const OriginalWebSocket = window.WebSocket;
    class Observed extends OriginalWebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols as never);
        const p = new URL(String(url), window.location.href).pathname;
        this.addEventListener('open', () => win.__WS_OPENED__?.push(p));
        this.addEventListener('close', (e) => win.__WS_CLOSED__?.push(`${p}:${e.code}`));
      }
    }
    Object.setPrototypeOf(Observed, OriginalWebSocket);
    window.WebSocket = Observed as typeof WebSocket;
  });
}

test.describe.configure({ mode: 'serial' });
test.use({ viewport: { width: 1600, height: 1000 }, deviceScaleFactor: 1 });

for (const [index, item] of CASES.entries()) {
  test(item.name, async ({ page }) => {
    test.skip(!process.env.RP_CAPTURE_DIR || !process.env.RP_CAPTURE_PCM_DIR,
      'Set RP_CAPTURE_DIR and RP_CAPTURE_PCM_DIR to capture');
    test.setTimeout(120_000);
    const output = path.resolve(process.env.RP_CAPTURE_DIR!);
    const pcmDir = path.resolve(process.env.RP_CAPTURE_PCM_DIR!);
    await mkdir(output, { recursive: true });
    const stateFile = path.join(output, `${item.name}-input.json`);
    await writeFile(stateFile, JSON.stringify({ mode: item.mode, filter_width: item.width, cw_pitch: item.pitch }));
    const port = journeyPort(18830 + index);
    const server = await startJourneyServer(port, 14_100_000, [
      '--audio', '--rx-pcm-file', path.join(pcmDir, `${item.name}.pcm`),
      '--initial-state-json', stateFile,
    ]);
    const logs: string[] = [];
    page.on('console', (m) => logs.push(`console:${m.type()}:${m.text()}`));
    page.on('pageerror', (e) => logs.push(`pageerror:${e.message}`));
    page.on('requestfailed', (r) => logs.push(`reqfail:${r.url()}:${r.failure()?.errorText}`));
    try {
      const frames: ScopeFrame[] = [];
      let rawFrames = 0;
      page.on('websocket', (socket) => {
        if (!socket.url().endsWith('/api/v1/scope')) return;
        socket.on('framereceived', ({ payload }) => {
          if (typeof payload === 'string') return;
          rawFrames += 1;
          try {
            const parsed = parseCurrentScopeFrame(Uint8Array.from(payload).buffer,
              { source: 'audio_fft', sourceId: 'audio_fft', epoch: 0 });
            if (parsed.ok && parsed.frame.source === 'audio_fft') {
              frames.push(parsed.frame);
              if (frames.length > 400) frames.shift();
            }
          } catch { /* non-audio frame on the shared socket */ }
        });
      });
      await installWsLog(page);
      await page.goto(`http://127.0.0.1:${port}/?ui=v2`, { waitUntil: 'domcontentloaded' });
      // The operator-journey connection pin: control socket connected, no veil.
      await expect(page.locator('[role="status"][title="Control WebSocket: connected"]'),
        logs.join('\n')).toBeVisible({ timeout: 30_000 });
      await expect(page.locator('.control-link-lost')).toHaveCount(0);
      const centre = page.locator('.spectrum-panel.audio-fft').first();
      await expect(centre, logs.join('\n')).toBeVisible({ timeout: 30_000 });
      try {
        await expect.poll(() => frames.length, { timeout: 30_000 }).toBeGreaterThan(2);
      } catch (error) {
        const ws = await page.evaluate(() => {
          const win = window as Window & { __WS_OPENED__?: string[]; __WS_CLOSED__?: string[] };
          const panels = [...document.querySelectorAll('.spectrum-panel')].map((el) => {
            const r = el.getBoundingClientRect();
            return { cls: el.className, box: [r.x, r.y, r.width, r.height],
              sub: el.getAttribute('data-scope-subscription')?.slice(0, 200) };
          });
          return { opened: win.__WS_OPENED__ ?? [], closed: win.__WS_CLOSED__ ?? [], panels,
            audioPanels: document.querySelectorAll('.audio-spectrum-panel').length };
        }).catch(() => null);
        const stateNow = await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)
          .then(async (r) => ({ status: r.status(), body: (await r.text()).slice(0, 400) }))
          .catch((e) => ({ status: 0, body: String(e) }));
        await writeFile(path.join(output, `${item.name}-debug.json`), JSON.stringify({
          rawFrames, decodedFrames: frames.length, ws, stateNow, pageLogs: logs.slice(-30),
        }, null, 2) + '\n');
        throw error;
      }
      await page.waitForTimeout(5000);
      const state = await (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json() as {
        cwPitch?: number;
        main?: { mode?: string; filterWidth?: number; freqHz?: number };
      };
      const frame = frames.at(-1)!;
      await centre.scrollIntoViewIfNeeded();
      await centre.screenshot({ path: path.join(output, `${item.name}.png`) });
      await writeFile(path.join(output, `${item.name}.json`), JSON.stringify({
        case: item.name,
        frameWidth: frame.width,
        viewHz: [frame.viewStartHz, frame.viewEndHz],
        coverageHz: [frame.coverageStartHz, frame.coverageEndHz],
        decodedAudioFftFrames: frames.length,
        observed: {
          mode: state.main?.mode ?? null, filterWidth: state.main?.filterWidth ?? null,
          cwPitch: state.cwPitch ?? null, freqHz: state.main?.freqHz ?? null,
        },
        stateMain: state.main ?? null,
        pageLogs: logs.slice(-20),
      }, null, 2) + '\n');
    } finally {
      await server.kill();
    }
  });
}

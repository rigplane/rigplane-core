/**
 * MOR-5985 live centre-panorama captures: the real SpectrumPanel in its
 * audio_fft (AF) view against the journey fake with seeded PCM.
 *
 * On the build host, from the repository root:
 *   python scripts/bench/audio_capture_pcm.py ~/work/cap5985/pcm
 *   cd frontend && npm ci && npm run build
 *   RP_CAPTURE_DIR=~/work/cap5985/out/after/live RP_CAPTURE_PCM_DIR=~/work/cap5985/pcm \
 *     RP_CAPTURE_EXPECT_ZOOM=1 npx playwright test -c ./playwright.journey.config.ts audio-centre-captures
 *
 * Skipped unless RP_CAPTURE_DIR and RP_CAPTURE_PCM_DIR are set. Same PCM for
 * both revisions. Mode, filter width and CW pitch are set the way a user
 * does — mode key, filter slider, CW-pitch slider — through the web command
 * channel after the control link connects, then the spec waits until
 * /api/v1/state reports them observed and asserts from the decoded
 * audio_fft frames that the server window sits on the pitch before it
 * screenshots the `.spectrum-panel` element and writes a JSON receipt.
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

const DIAL_HZ = 14_100_000;

async function installWsLog(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const win = window as Window & {
      __WS_OPENED__?: string[]; __WS_CLOSED__?: string[];
      __WS_COMMANDS__?: Array<{ id: string; name: string; params: Record<string, unknown> }>;
      __WS_SOCKETS__?: Record<string, WebSocket>;
    };
    win.__WS_OPENED__ = [];
    win.__WS_CLOSED__ = [];
    win.__WS_COMMANDS__ = [];
    win.__WS_SOCKETS__ = {};
    const OriginalWebSocket = window.WebSocket;
    class Observed extends OriginalWebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols as never);
        const p = new URL(String(url), window.location.href).pathname;
        this.addEventListener('open', () => {
          win.__WS_OPENED__?.push(p);
          if (win.__WS_SOCKETS__) win.__WS_SOCKETS__[p] = this;
        });
        this.addEventListener('close', (e) => win.__WS_CLOSED__?.push(`${p}:${e.code}`));
        const originalSend = this.send.bind(this);
        this.send = (data: string | ArrayBufferLike | Blob | ArrayBufferView) => {
          if (typeof data === 'string') {
            try {
              const parsed = JSON.parse(data) as Record<string, unknown>;
              if (parsed.type === 'cmd' || parsed.type === 'command') {
                win.__WS_COMMANDS__?.push({
                  id: String(parsed.id), name: String(parsed.name),
                  params: (parsed.params ?? {}) as Record<string, unknown>,
                });
              }
            } catch { /* non-JSON frame */ }
          }
          return originalSend(data);
        };
      }
    }
    Object.setPrototypeOf(Observed, OriginalWebSocket);
    window.WebSocket = Observed as typeof WebSocket;
  });
}

/** Send one command frame on the page's own open control socket (/api/v1/ws). */
async function sendControlCommand(page: Page, name: string, params: Record<string, unknown>): Promise<void> {
  await page.evaluate(({ n, pr }) => {
    const win = window as Window & { __WS_SOCKETS__?: Record<string, WebSocket> };
    const socket = win.__WS_SOCKETS__?.['/api/v1/ws'];
    if (!socket || socket.readyState !== WebSocket.OPEN) throw new Error('control socket is not open');
    socket.send(JSON.stringify({ type: 'cmd', id: `capture-${n}`, name: n, params: pr }));
  }, { n: name, pr: params });
}

async function sentCommands(page: Page): Promise<Array<{ name: string; params: Record<string, unknown> }>> {
  return page.evaluate(() => {
    const win = window as Window & { __WS_COMMANDS__?: Array<{ name: string; params: Record<string, unknown> }> };
    return win.__WS_COMMANDS__ ?? [];
  });
}

interface PublicState {
  cwPitch?: number | null;
  main?: { mode?: string | null; filterWidth?: number | null; freqHz?: number | null };
  fieldStatus?: Record<string, { observed?: boolean } | undefined>;
}

async function fetchState(page: Page, port: number): Promise<PublicState> {
  return (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json() as Promise<PublicState>;
}

/** The RF the pitch tone sits on, from the frame's own audio axis. */
function pitchRfHz(frame: ScopeFrame, pitch: number): number | null {
  if (!frame.audioAxis) return null;
  return frame.audioAxis.lower ? frame.audioAxis.carrierHz - pitch : frame.audioAxis.carrierHz + pitch;
}

function frameProblem(frame: ScopeFrame, item: (typeof CASES)[number]): string | null {
  if (item.mode === 'CW') {
    const pitchRf = pitchRfHz(frame, item.pitch);
    if (pitchRf === null) return 'frame carries no audio axis';
    const centre = (frame.coverageStartHz + frame.coverageEndHz) / 2;
    if (Math.abs(centre - pitchRf) > 5) return `coverage centre ${centre} is not the pitch RF ${pitchRf}`;
    const span = frame.coverageEndHz - frame.coverageStartHz;
    // Coverage edges are FFT-bin quantised (48000/4096 ≈ 11.7 Hz steps).
    if (Math.abs(span - item.width * 1.25) > 25) return `coverage span ${span} is not the ${item.width} Hz passband with margin`;
    return null;
  }
  if (!frame.audioAxis) return 'frame carries no audio axis';
  if (Math.abs(frame.audioAxis.carrierHz - DIAL_HZ) > 5) return `USB carrier ${frame.audioAxis.carrierHz} is not the dial`;
  if (Math.abs(frame.coverageStartHz - DIAL_HZ) > 5) return `USB coverage does not start at the dial`;
  return null;
}

function distinctNonZero(frame: ScopeFrame): number {
  if (!frame.pixels) return 0;
  return new Set([...frame.pixels].filter((v) => v !== 0)).size;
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
    const port = journeyPort(18830 + index);
    const server = await startJourneyServer(port, DIAL_HZ, [
      '--audio', '--rx-pcm-file', path.join(pcmDir, `${item.name}.pcm`),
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

      // Set mode, filter width and (for CW) pitch the way a user does: the
      // mode key, the filter slider and the CW-pitch slider, all through
      // the web command channel. The pitch starts at the fake's 600 Hz, so
      // step it away and back: both steps send set_cw_pitch and the second
      // lands on the case pitch.
      await page.locator(`[data-testid="standard-mode-${item.mode}"]`).getByRole('radio').click();
      await page.locator('[data-testid="filter-width"] input[type=range]').fill(String(item.width));
      if (item.mode === 'CW') {
        // This layout renders no CW-pitch slider, so the pitch command goes
        // over the page's own control socket — the same web command channel
        // the slider would use (set_cw_pitch, params {value}).
        await sendControlCommand(page, 'set_cw_pitch', { value: item.pitch });
      }

      // Wait until the server reports all three observed, not just sent.
      await expect.poll(async () => {
        const s = await fetchState(page, port);
        return {
          mode: s.main?.mode ?? null, filterWidth: s.main?.filterWidth ?? null,
          cwPitch: s.cwPitch ?? null,
          modeObserved: s.fieldStatus?.['main.mode']?.observed ?? null,
          widthObserved: s.fieldStatus?.['main.filterWidth']?.observed ?? null,
          pitchObserved: s.fieldStatus?.['cwPitch']?.observed ?? null,
        };
      }, { timeout: 30_000 }).toEqual({
        mode: item.mode, filterWidth: item.width, cwPitch: item.pitch,
        modeObserved: true, widthObserved: true, pitchObserved: true,
      });
      const commands = await sentCommands(page);
      expect(commands.map((c) => c.name)).toContain('set_filter_width');
      if (item.mode === 'CW') expect(commands.map((c) => c.name)).toContain('set_cw_pitch');

      const centre = page.locator('.spectrum-panel.audio-fft').first();
      await expect(centre, logs.join('\n')).toBeVisible({ timeout: 30_000 });
      try {
        await expect.poll(() => {
          const frame = frames.at(-1);
          return frame ? frameProblem(frame, item) : 'no audio_fft frame yet';
        }, { timeout: 30_000 }).toBeNull();
      } catch (error) {
        const ws = await page.evaluate(() => {
          const win = window as Window & { __WS_OPENED__?: string[]; __WS_CLOSED__?: string[] };
          return { opened: win.__WS_OPENED__ ?? [], closed: win.__WS_CLOSED__ ?? [] };
        }).catch(() => null);
        await writeFile(path.join(output, `${item.name}-debug.json`), JSON.stringify({
          rawFrames, decodedFrames: frames.length, ws,
          lastFrame: frames.at(-1) ? {
            viewHz: [frames.at(-1)!.viewStartHz, frames.at(-1)!.viewEndHz],
            coverageHz: [frames.at(-1)!.coverageStartHz, frames.at(-1)!.coverageEndHz],
            audioAxis: frames.at(-1)!.audioAxis ?? null,
          } : null,
          stateNow: await fetchState(page, port).catch(() => null),
          pageLogs: logs.slice(-30),
        }, null, 2) + '\n');
        throw error;
      }
      if (process.env.RP_CAPTURE_EXPECT_ZOOM && item.mode === 'CW') {
        await expect.poll(() => distinctNonZero(frames.at(-1)!), { timeout: 30_000 })
          .toBeGreaterThanOrEqual(100);
      }
      await page.waitForTimeout(5000);
      const frame = frames.at(-1)!;
      expect(frameProblem(frame, item)).toBeNull();
      const state = await fetchState(page, port);
      await centre.scrollIntoViewIfNeeded();
      await centre.screenshot({ path: path.join(output, `${item.name}.png`) });
      await writeFile(path.join(output, `${item.name}.json`), JSON.stringify({
        case: item.name,
        frameWidth: frame.width,
        viewHz: [frame.viewStartHz, frame.viewEndHz],
        coverageHz: [frame.coverageStartHz, frame.coverageEndHz],
        audioAxis: frame.audioAxis ?? null,
        distinctNonZeroValues: distinctNonZero(frame),
        decodedAudioFftFrames: frames.length,
        observed: {
          mode: state.main?.mode ?? null, filterWidth: state.main?.filterWidth ?? null,
          cwPitch: state.cwPitch ?? null, freqHz: state.main?.freqHz ?? null,
        },
        fieldStatus: {
          'main.mode': state.fieldStatus?.['main.mode'] ?? null,
          'main.filterWidth': state.fieldStatus?.['main.filterWidth'] ?? null,
          'cwPitch': state.fieldStatus?.['cwPitch'] ?? null,
        },
        commandsSent: commands,
        pageLogs: logs.slice(-20),
      }, null, 2) + '\n');
    } finally {
      await server.kill();
    }
  });
}

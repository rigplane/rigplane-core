import { rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';
import { journeyPort } from './server-process';
import { installPlaybackWitness, playbackAudibleBuffers } from '../remote/station';

/**
 * MOR-6689: a radio whose USB goes away loses its sound device too.
 *
 * Against the third config webServer (tests/e2e/journey_sim_audio_web_server.py):
 * the real WebServer, the real YaesuCatRadio over socket:// to the FTX-1
 * serial simulator, and the real UsbAudioDriver on the simulated radio USB
 * sound device that follows the fake's usb_vanish / usb_reappear. The seam
 * file vanishes the whole USB (CAT port and sound device together), the way
 * powering the radio off does.
 *
 * LIVE playback waits for the radio while USB is gone. A separate audio
 * request proves the station refuses RX without the sound device. After USB
 * returns, LIVE restarts without user action and the playback witness proves
 * fresh non-zero buffers reach a running AudioContext.
 */

const SIM_AUDIO_PORT = journeyPort(18782);
const SIM_AUDIO_URL = `http://127.0.0.1:${SIM_AUDIO_PORT}`;
// The seam file lives in the OS temporary directory, outside the
// Playwright outputDir the journey config wipes at the start of each run,
// and keeps the port in its name so parallel runs do not share one.
const SEAM_FILE = path.join(tmpdir(), `mor-6689-usb-seam-${SIM_AUDIO_PORT}`);

interface WsAudioErrorRecord {
  message: string;
  reason?: string;
}

async function installAudioInterceptor(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const win = window as Window & {
      __WS_AUDIO_STARTS__?: string[];
      __WS_AUDIO_ERRORS__?: WsAudioErrorRecord[];
    };
    win.__WS_AUDIO_STARTS__ = [];
    win.__WS_AUDIO_ERRORS__ = [];
    const OriginalWebSocket = window.WebSocket;

    class InterceptedWebSocket extends OriginalWebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols as never);
        const socketPath = new URL(String(url), window.location.href).pathname;
        if (socketPath !== '/api/v1/audio') return;
        this.addEventListener('message', (event: MessageEvent) => {
          if (typeof event.data !== 'string') return;
          try {
            const parsed = JSON.parse(event.data) as Record<string, unknown>;
            if (parsed.type === 'error') {
              win.__WS_AUDIO_ERRORS__?.push({
                message: String(parsed.message),
                reason: typeof parsed.reason === 'string' ? parsed.reason : undefined,
              });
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
              if (parsed.type === 'audio_start') {
                win.__WS_AUDIO_STARTS__?.push(String(parsed.direction ?? ''));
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

async function audioStarts(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const win = window as Window & { __WS_AUDIO_STARTS__?: string[] };
    return win.__WS_AUDIO_STARTS__ ?? [];
  });
}

async function audioErrors(page: Page): Promise<WsAudioErrorRecord[]> {
  return page.evaluate(() => {
    const win = window as Window & { __WS_AUDIO_ERRORS__?: WsAudioErrorRecord[] };
    return win.__WS_AUDIO_ERRORS__ ?? [];
  });
}

/** audio_start refusals: the production error frame on the audio socket. */
async function audioStartRefusals(page: Page): Promise<WsAudioErrorRecord[]> {
  return (await audioErrors(page)).filter((frame) =>
    frame.message.startsWith('audio_start: RX audio failed to start:'));
}

test.describe('simulated radio USB vanish (MOR-6689)', () => {
  test.use({ baseURL: SIM_AUDIO_URL });

  test('LIVE audio waits while the radio USB is gone and returns on its own', async ({ page }) => {
    test.setTimeout(300_000);
    await rm(SEAM_FILE, { force: true });
    await installAudioInterceptor(page);
    await installPlaybackWitness(page);

    const monitor = page.getByTestId('rx-audio-monitor');
    const liveChoice = page.getByTestId('rx-audio-monitor-live');
    const radioReady = async () =>
      ((await (await page.request.get('/api/v1/state')).json()) as {
        connection?: { radioReady?: boolean };
      }).connection?.radioReady;

    try {
      await page.goto('/?ui=v2', { waitUntil: 'domcontentloaded' });
      await expect(page.locator('[role="status"][title="Control WebSocket: connected"]')).toBeVisible();
      await expect.poll(radioReady, { timeout: 30_000 }).toBe(true);
      await expect(monitor).toHaveAttribute('data-monitor-mode', 'local');
      await expect(liveChoice).toBeVisible();

      // Press LIVE: non-zero receive buffers reach a running AudioContext.
      // The simulated sound device sends a non-silent tone (see
      // rigplane_testkit/usb_audio.py), so an audible buffer also proves
      // the device itself is not sending all-zero PCM.
      await liveChoice.click({ timeout: 10_000 });
      await expect(monitor).toHaveAttribute('data-monitor-mode', 'live');
      await expect.poll(async () => (await audioStarts(page)).filter((d) => d === 'rx').length)
        .toBeGreaterThanOrEqual(1);
      await expect
        .poll(() => playbackAudibleBuffers(page), { timeout: 30_000 })
        .toBeGreaterThan(0);
      expect(await audioStartRefusals(page)).toEqual([]);

      // Vanish the whole USB: CAT port and sound device.
      const startsBeforeOutage = (await audioStarts(page)).length;
      await writeFile(SEAM_FILE, 'vanish');

      // Wait for the station to report the radio is not ready.
      await expect.poll(radioReady, { timeout: 30_000 }).toBe(false);

      // Observe the outage, stopping early if the page tries to restart audio.
      await page.waitForFunction(({ baseline, start }) => {
        const win = window as Window & { __WS_AUDIO_STARTS__?: string[] };
        return (win.__WS_AUDIO_STARTS__?.length ?? 0) > baseline || performance.now() - start >= 15_000;
      }, { baseline: startsBeforeOutage, start: await page.evaluate(() => performance.now()) },
      { polling: 100, timeout: 20_000 });
      expect((await audioStarts(page)).length).toBe(startsBeforeOutage);
      expect(await audioStartRefusals(page)).toEqual([]);
      expect(await radioReady()).toBe(false);

      // A separate socket confirms the station refuses RX without the device.
      const refusal = await page.evaluate(() => new Promise<string>((resolve, reject) => {
        const socket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/v1/audio`);
        const timer = setTimeout(() => finish(new Error('Timed out waiting for audio refusal')), 10_000);
        const finish = (error?: Error, message?: string) => {
          clearTimeout(timer);
          socket.close();
          if (error) reject(error);
          else resolve(message!);
        };
        socket.addEventListener('open', () => socket.send(JSON.stringify({ type: 'audio_start', direction: 'rx' })));
        socket.addEventListener('error', () => finish(new Error('Audio socket failed')));
        socket.addEventListener('close', () => finish(new Error('Audio socket closed before refusal')));
        socket.addEventListener('message', (event) => {
          if (typeof event.data !== 'string') return;
          const frame = JSON.parse(event.data) as { type?: string; message?: string };
          if (frame.type === 'error') finish(undefined, frame.message ?? '');
        });
      }));
      expect(refusal).toMatch(/^audio_start: RX audio failed to start:/);
      // Subtract the request and refusal made by the separate socket.
      expect((await audioStarts(page)).length - 1).toBe(startsBeforeOutage);
      expect((await audioStartRefusals(page)).length - 1).toBe(0);

      // Reappear. No user action from here on.
      const audibleBeforeReturn = await playbackAudibleBuffers(page);
      await rm(SEAM_FILE, { force: true });

      // Sound is back on its own: several fresh non-zero receive
      // buffers are scheduled on a running AudioContext. The simulated
      // device sends a non-silent tone, so this also fails on all-zero
      // PCM, on dropped buffers, and on a suspended context.
      await expect.poll(radioReady, { timeout: 60_000 }).toBe(true);
      await expect
        .poll(() => playbackAudibleBuffers(page), { timeout: 60_000 })
        .toBeGreaterThanOrEqual(audibleBeforeReturn + 5);
      await expect(monitor).toHaveAttribute('data-monitor-mode', 'live');
      expect((await audioStarts(page)).length - 1).toBeGreaterThan(startsBeforeOutage);
      expect((await audioStartRefusals(page)).length - 1).toBe(0);
    } finally {
      await rm(SEAM_FILE, { force: true });
    }
  });
});

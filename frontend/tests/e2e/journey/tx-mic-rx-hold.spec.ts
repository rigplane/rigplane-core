import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';
import { validateManagedTransmitDocument } from '../../../src/lib/types/managed-transmit';
import { journeyPort, startJourneyServer, type JourneyServerHandle } from './server-process';
import { expectControlLink, simNowMs, simState, simUnkeyLatencyMs, STATION_ORIGIN } from '../remote/station';

/**
 * MOR-4594 / MOR-4591, end to end against the Core simulator: the real UI
 * PTT, the real page audio stack and the real server, over the IC-7610 LAN
 * simulator of tests/e2e/remote_web_server.py (the station of the remote
 * rows). That station is started here through startJourneyServer on the
 * remote rows' own base ports, 18780 for the server and 18781 for its
 * sidecar (both shifted together by JOURNEY_PORT_OFFSET on sharded legs),
 * which report the simulator's keyed state and the TX audio frames it
 * received; the remote matrix is not part of the journey leg, so the ports
 * are free there. No radio, no transmission.
 *
 *  1. TX with a microphone that is not 48 kHz mono: Chromium's own fake
 *     capture device fed a 44.1 kHz stereo WAV (the device delivers the
 *     file's format to the page, which the row reads back from the first
 *     microphone frame), and a 16 kHz mono microphone (the fake device only
 *     delivers 44.1 kHz stereo here, so the page's getUserMedia returns a
 *     16 kHz mono stream). PTT must key, TX audio must reach the radio, the
 *     page must show no "TX audio stopped" toast, and the release or UNKEY
 *     must unkey. Both layouts: the desktop KEY/UNKEY pair and the phone
 *     hold button.
 *  2. Receive playback is held while transmitting. While the simulator's
 *     receive audio plays, the press empties the play queue and nothing new
 *     is scheduled (receive frames keep arriving on the wire) until the
 *     release, after which playback resumes. The same holds when the audio
 *     socket drops and reconnects during the transmission. A microphone
 *     that is still opening already holds playback, and one that then
 *     cannot start gives playback back.
 *
 *  3. A start that waits says for what (MOR-6408): the microphone never
 *     answers, so the page names the permission or the transmit sound after a
 *     second, clear of the frequency and the transmit keys, and the release
 *     takes the text away with nothing keyed. Each row saves a picture.
 *
 * The rows fail on the 3.2.2 build: its encoder rejects the 44.1 kHz stereo
 * and 16 kHz microphones (PTT never keys), and it keeps playing receive
 * audio while transmitting.
 */

const SIGNAL_HZ = 1000;
const TX_STOPPED_TOAST = 'TX audio stopped';

/** A 16-bit PCM WAV holding a 1 kHz tone. */
function toneWav(sampleRate: number, channels: number): Buffer {
  const frames = sampleRate; // one second; the fake device loops the file
  const data = Buffer.alloc(frames * channels * 2);
  for (let frame = 0; frame < frames; frame += 1) {
    const sample = Math.round(8000 * Math.sin((2 * Math.PI * SIGNAL_HZ * frame) / sampleRate));
    for (let channel = 0; channel < channels; channel += 1) {
      data.writeInt16LE(sample, (frame * channels + channel) * 2);
    }
  }
  const header = Buffer.alloc(44);
  header.write('RIFF', 0);
  header.writeUInt32LE(36 + data.length, 4);
  header.write('WAVEfmt ', 8);
  header.writeUInt32LE(16, 16);
  header.writeUInt16LE(1, 20);
  header.writeUInt16LE(channels, 22);
  header.writeUInt32LE(sampleRate, 24);
  header.writeUInt32LE(sampleRate * channels * 2, 28);
  header.writeUInt16LE(channels * 2, 32);
  header.writeUInt16LE(16, 34);
  header.write('data', 36);
  header.writeUInt32LE(data.length, 40);
  return Buffer.concat([header, data]);
}

const wavDir = mkdtempSync(path.join(tmpdir(), 'tx-mic-rx-hold-'));
function wavFile(sampleRate: number, channels: number): string {
  const file = path.join(wavDir, `tone-${sampleRate}-${channels}.wav`);
  writeFileSync(file, toneWav(sampleRate, channels));
  return file;
}

const CHROMIUM_ARGS = ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream', '--mute-audio'];

/** What the page's audio stack did, read back from the page. */
interface PageWitness {
  /** AudioBufferSource.start() calls: receive audio scheduled to play. */
  starts: number;
  /** Sources still queued (not stopped, not ended) when the microphone was first requested. */
  queuedAtMic: number | null;
  /** Sources started and not yet ended or stopped. */
  active: number;
  /** Binary frames received on /api/v1/audio sockets. */
  rxFrames: number;
  /** /api/v1/audio sockets opened. */
  audioSockets: number;
  /** Format of the first frame the microphone stream delivered. */
  mic: { sampleRate: number; channels: number } | null;
}

type WitnessHost = { __W__: PageWitness & { sockets: WebSocket[] } };
type MicOverride = { __MIC__?: (constraints?: MediaStreamConstraints) => Promise<MediaStream> };

async function installWitness(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const witness: PageWitness & { sockets: WebSocket[] } = {
      starts: 0, queuedAtMic: null, active: 0, rxFrames: 0, audioSockets: 0, mic: null, sockets: [],
    };
    (window as unknown as WitnessHost).__W__ = witness;
    // Sources started and neither stopped explicitly nor ended.
    const queued = new Set<AudioBufferSourceNode>();
    const nativeStart = AudioBufferSourceNode.prototype.start;
    AudioBufferSourceNode.prototype.start = function (...args: [number?, number?, number?]) {
      witness.starts += 1;
      witness.active += 1;
      queued.add(this);
      this.addEventListener('ended', () => { witness.active -= 1; queued.delete(this); }, { once: true });
      return nativeStart.apply(this, args);
    };
    const nativeStop = AudioBufferSourceNode.prototype.stop;
    AudioBufferSourceNode.prototype.stop = function (...args: [number?]) {
      queued.delete(this);
      return nativeStop.apply(this, args);
    };
    const NativeWebSocket = window.WebSocket;
    window.WebSocket = new Proxy(NativeWebSocket, {
      construct(target, args: ConstructorParameters<typeof WebSocket>) {
        const socket = new target(...args);
        if (String(args[0]).includes('/api/v1/audio')) {
          witness.audioSockets += 1;
          witness.sockets.push(socket);
          socket.addEventListener('message', (event) => {
            if (typeof event.data !== 'string') witness.rxFrames += 1;
          });
        }
        return socket;
      },
    });
    // Record the format the microphone stream really delivers.
    const proto = Object.getPrototypeOf(navigator.mediaDevices);
    const nativeGetUserMedia = proto.getUserMedia;
    Object.defineProperty(proto, 'getUserMedia', {
      configurable: true,
      writable: true,
      value: async function (this: MediaDevices, constraints?: MediaStreamConstraints) {
        // The TX hold must flush the queued receive sources before microphone
        // acquisition proceeds.
        if (witness.queuedAtMic === null) witness.queuedAtMic = queued.size;
        const override = (window as unknown as MicOverride).__MIC__;
        const stream: MediaStream = await (override ? override(constraints) : nativeGetUserMedia.call(this, constraints));
        const probe = stream.getAudioTracks()[0].clone();
        const processor = new (window as unknown as {
          MediaStreamTrackProcessor: new (init: { track: MediaStreamTrack }) => { readable: ReadableStream<AudioData> };
        }).MediaStreamTrackProcessor({ track: probe });
        const reader = processor.readable.getReader();
        void reader.read().then(({ value }) => {
          if (value) witness.mic = { sampleRate: value.sampleRate, channels: value.numberOfChannels };
          value?.close();
          void reader.cancel();
          probe.stop();
        });
        return stream;
      },
    });
  });
}

const witnessOf = (page: Page): Promise<PageWitness> =>
  page.evaluate(() => {
    const { sockets: _sockets, ...rest } = (window as unknown as WitnessHost).__W__;
    return rest;
  });

/** A microphone whose start the test settles: `__MIC_FAIL__()` rejects the pending start. */
async function pendingMicrophone(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const host = window as unknown as MicOverride & { __MIC_FAIL__?: () => void };
    host.__MIC__ = () => new Promise<MediaStream>((_resolve, reject) => {
      host.__MIC_FAIL__ = () => reject(new DOMException('no microphone', 'NotFoundError'));
    });
  });
}

/** A microphone stream at a fixed rate and channel count, whatever the page asks for. */
async function fixedFormatMicrophone(page: Page, sampleRate: number, channels: number): Promise<void> {
  await page.addInitScript(([rate, count]) => {
    (window as unknown as MicOverride).__MIC__ = async () => {
      const context = new AudioContext({ sampleRate: rate });
      const oscillator = context.createOscillator();
      const destination = context.createMediaStreamDestination();
      destination.channelCount = count;
      destination.channelCountMode = 'explicit';
      oscillator.frequency.value = 1000;
      oscillator.connect(destination);
      oscillator.start();
      await context.resume();
      return destination.stream;
    };
  }, [sampleRate, channels] as const);
}

async function managedTransmit() {
  const response = await fetch(`${STATION_ORIGIN}/api/v1/managed-transmit`);
  return validateManagedTransmitDocument(await response.json());
}

async function expectKeyedOnServer(): Promise<void> {
  await expect.poll(async () => (await simState()).ptt_on).toBe(true);
  await expect.poll(async () => {
    const document = await managedTransmit();
    // The phone's hold button asks for a 'ptt' intent, the desktop key for 'transmit'.
    return document.managedTransmit.status === 'available' && document.managedTransmit.intent.kind !== 'rx'
      && document.txObservation.observedPtt === 'on';
  }).toBe(true);
}

async function openUi(page: Page): Promise<void> {
  await page.goto(`${STATION_ORIGIN}/?ui=v2`, { waitUntil: 'domcontentloaded' });
  await expectControlLink();
}

let station: JourneyServerHandle;
test.beforeAll(async () => {
  // Same shifted port the station helpers read back: STATION_ORIGIN and the
  // sidecar both derive from journeyPort(18780) in remote/station.ts.
  station = await startJourneyServer(journeyPort(18780), null, [], 'tests/e2e/remote_web_server.py');
});
test.afterAll(async () => {
  await station?.kill();
});

const toast = (page: Page) => page.getByText(TX_STOPPED_TOAST);

/** The two PTT controls of the UI: the desktop key/unkey pair and the phone hold button. */
interface Layout {
  name: string;
  viewport: { width: number; height: number };
  /** Press the PTT; resolves with the press time (ms). */
  key(page: Page): Promise<number>;
  /** Release / unkey. */
  unkey(page: Page): Promise<void>;
  /** Choose the LIVE receive monitor, so receive audio plays in the page. */
  listen(page: Page): Promise<void>;
}

const LAYOUTS: readonly Layout[] = [
  {
    name: 'desktop',
    viewport: { width: 1728, height: 1200 },
    async key(page) {
      const key = page.getByTestId('rx-tx-key');
      await expect(key).toBeVisible();
      const pressedAtMs = await simNowMs();
      await key.click({ timeout: 10_000 });
      return pressedAtMs;
    },
    async unkey(page) {
      await page.getByTestId('rx-tx-unkey').click({ timeout: 10_000 });
    },
    async listen(page) {
      await page.getByTestId('rx-audio-monitor-live').click({ timeout: 10_000 });
    },
  },
  {
    name: 'phone',
    viewport: { width: 430, height: 932 },
    async key(page) {
      const ptt = page.getByRole('button', { name: 'Push to talk' });
      await expect(ptt).toBeVisible();
      await ptt.hover();
      const pressedAtMs = await simNowMs();
      await page.mouse.down();
      return pressedAtMs;
    },
    async unkey(page) {
      await page.mouse.up();
    },
    async listen(page) {
      await page.getByRole('button', { name: 'LIVE', exact: true }).click({ timeout: 10_000 });
    },
  },
];

const MICROPHONES = [
  { name: '44.1 kHz stereo (Chromium fake capture device fed a WAV)', rate: 44_100, channels: 2, wav: true },
  { name: '16 kHz mono', rate: 16_000, channels: 1, wav: false },
] as const;

for (const mic of MICROPHONES) for (const layout of LAYOUTS) {
  const micTest = test.extend({
    launchOptions: {
      args: mic.wav
        ? [...CHROMIUM_ARGS, `--use-file-for-fake-audio-capture=${wavFile(mic.rate, mic.channels)}`]
        : CHROMIUM_ARGS,
    },
  });
  micTest.describe(`TX with a ${mic.name} microphone, ${layout.name} layout`, () => {
    micTest.use({ permissions: ['microphone'], viewport: layout.viewport });
    micTest('PTT keys, TX audio reaches the radio, release unkeys', async ({ page }) => {
      await installWitness(page);
      if (!mic.wav) await fixedFormatMicrophone(page, mic.rate, mic.channels);
      await openUi(page);
      const framesBefore = (await simState()).tx_audio_signal_frames;

      const pressedAtMs = await layout.key(page);
      await expectKeyedOnServer();
      await expect.poll(async () => (await simState()).tx_audio_signal_frames).toBeGreaterThan(framesBefore);
      // The microphone really delivered the format under test.
      await expect.poll(async () => (await witnessOf(page)).mic).toEqual({ sampleRate: mic.rate, channels: mic.channels });
      await expect(toast(page)).toHaveCount(0);

      const releasedAtMs = await simNowMs();
      await layout.unkey(page);
      expect(await simUnkeyLatencyMs(pressedAtMs, releasedAtMs)).toBeLessThanOrEqual(1000);
      await expect.poll(async () => (await managedTransmit()).txObservation.observedPtt).toBe('off');
      await expect(toast(page)).toHaveCount(0);
    });
  });
}

// ---------------------------------------------------------------------------
// 2. Receive playback is held while transmitting.

/** The page is playing receive audio from the simulator. */
async function listening(page: Page, layout: Layout): Promise<void> {
  await installWitness(page);
  await openUi(page);
  await layout.listen(page);
  await expect.poll(async () => (await witnessOf(page)).active).toBeGreaterThan(0);
}

/** Receive frames keep arriving on the wire: wait for `count` more of them. */
async function receiveMore(page: Page, count: number): Promise<void> {
  const from = (await witnessOf(page)).rxFrames;
  await expect.poll(async () => (await witnessOf(page)).rxFrames - from).toBeGreaterThanOrEqual(count);
}

/** Playback is held: everything queued was stopped explicitly before the
 *  microphone started — not left to end on its own — and nothing new is
 *  scheduled although receive frames keep arriving. */
async function expectHeld(page: Page): Promise<void> {
  // With the hold's flush removed the queued sources still end by
  // themselves, so `active` drains to 0 on its own: only what is still queued
  // at the microphone request pins the flush. An empty queue there (a late
  // receive frame) leaves nothing to stop and is held too.
  await expect.poll(async () => (await witnessOf(page)).queuedAtMic).not.toBeNull();
  expect((await witnessOf(page)).queuedAtMic).toBe(0);
  await expect.poll(async () => (await witnessOf(page)).active).toBe(0);
  const held = (await witnessOf(page)).starts;
  await receiveMore(page, 10);
  const after = await witnessOf(page);
  expect(after.starts).toBe(held);
  expect(after.active).toBe(0);
}

async function expectPlaying(page: Page): Promise<void> {
  const from = (await witnessOf(page)).starts;
  await expect.poll(async () => (await witnessOf(page)).starts - from).toBeGreaterThanOrEqual(5);
}

const rxTest = test.extend({ launchOptions: { args: CHROMIUM_ARGS } });

for (const layout of LAYOUTS) {
  rxTest.describe(`receive playback is held while transmitting, ${layout.name} layout`, () => {
    rxTest.use({ permissions: ['microphone'], viewport: layout.viewport });

    rxTest('held from the press to the release, playing again after', async ({ page }) => {
      await fixedFormatMicrophone(page, 48_000, 1);
      await listening(page, layout);

      const pressedAtMs = await layout.key(page);
      await expectKeyedOnServer();
      await expectHeld(page);

      const releasedAtMs = await simNowMs();
      await layout.unkey(page);
      await simUnkeyLatencyMs(pressedAtMs, releasedAtMs);
      await expectPlaying(page);
    });

    rxTest('an audio reconnect during the transmission stays held', async ({ page }) => {
      await fixedFormatMicrophone(page, 48_000, 1);
      await listening(page, layout);

      const pressedAtMs = await layout.key(page);
      await expectKeyedOnServer();
      await expectHeld(page);

      const socketsBefore = (await witnessOf(page)).audioSockets;
      await page.evaluate(() => {
        const { sockets } = (window as unknown as WitnessHost).__W__;
        for (const socket of sockets) if (socket.readyState === WebSocket.OPEN) socket.close();
      });
      await expect.poll(async () => (await witnessOf(page)).audioSockets).toBeGreaterThan(socketsBefore);
      await expectHeld(page);

      const releasedAtMs = await simNowMs();
      await layout.unkey(page);
      await simUnkeyLatencyMs(pressedAtMs, releasedAtMs);
      await expectPlaying(page);
    });

    rxTest('a microphone that cannot start gives playback back', async ({ page }) => {
      await pendingMicrophone(page);
      await listening(page, layout);

      await layout.key(page);
      // The microphone is still opening: playback is already held.
      await expectHeld(page);
      await page.evaluate(() => (window as unknown as { __MIC_FAIL__: () => void }).__MIC_FAIL__());
      await expectPlaying(page);
      expect((await simState()).ptt_on).toBe(false);
      await layout.unkey(page).catch(() => undefined);
    });
  });
}

// ---------------------------------------------------------------------------
// 3. A start that waits says for what (MOR-6408).

const WAIT_LAYOUTS: ReadonlyArray<Layout & { frequency: string | null; keys: string[] }> = [
  { ...LAYOUTS[0], frequency: null, keys: ['[data-testid="rx-tx-key"]', '[data-testid="rx-tx-unkey"]'] },
  { ...LAYOUTS[1], name: 'phone portrait', viewport: { width: 390, height: 844 }, frequency: '.m-vfo-freq', keys: ['.ptt-fab'] },
  {
    ...LAYOUTS[1],
    name: 'phone landscape',
    viewport: { width: 844, height: 390 },
    async key(page) {
      const ptt = page.locator('.m-ls-ptt');
      await expect(ptt).toBeVisible();
      await ptt.hover();
      const pressedAtMs = await simNowMs();
      await page.mouse.down();
      return pressedAtMs;
    },
    frequency: '.m-ls-vfo',
    keys: ['.m-ls-ptt'],
  },
];

const WAITS = [
  {
    wait: 'permission', permission: 'prompt', text: {
      'en-US': 'Waiting for permission to use the microphone.', 'ru-RU': 'Ждём разрешения на использование микрофона.',
    },
  },
  {
    wait: 'sound', permission: 'granted', text: {
      'en-US': 'Waiting for the transmit sound…', 'ru-RU': 'Ждём, когда включится звук для передачи…',
    },
  },
] as const;

for (const layout of WAIT_LAYOUTS) for (const { wait, permission, text } of WAITS) for (const locale of ['en-US', 'ru-RU'] as const) {
  rxTest.describe(`waiting for the ${wait}, ${layout.name} layout, ${locale}`, () => {
    rxTest.use({ permissions: ['microphone'], viewport: layout.viewport });

    rxTest('says so while the press waits, covers no key, and goes with the release', async ({ page }, testInfo) => {
      // installWitness routes getUserMedia to the pending microphone; without
      // it Chromium's fake device answers at once and nothing waits.
      await installWitness(page);
      await pendingMicrophone(page);
      await page.addInitScript(([state, language]) => {
        localStorage.setItem('rigplane.i18n.locale', language);
        navigator.permissions.query = async () => ({ state }) as PermissionStatus;
      }, [permission, locale] as const);
      await openUi(page);
      const notice = page.getByTestId('tx-audio-wait');
      await expect(notice).toHaveCount(0);

      await layout.key(page);
      // The page asked for the microphone, and it is the one that stays silent.
      await expect.poll(async () => (await witnessOf(page)).queuedAtMic).not.toBeNull();
      await expect(notice).toBeVisible();
      await expect(notice).toContainText(text[locale]);
      await expect(notice, 'the text would take presses').toHaveCSS('pointer-events', 'none');
      const box = (await notice.boundingBox())!;
      for (const selector of [...layout.keys, ...(layout.frequency === null ? [] : [layout.frequency])]) {
        const other = page.locator(selector).first();
        await expect(other, `${selector} is not on the page — the row proves nothing`).toBeVisible();
        const rect = (await other.boundingBox())!;
        expect(box.x + box.width <= rect.x + 0.5 || box.x >= rect.x + rect.width - 0.5
          || box.y + box.height <= rect.y + 0.5 || box.y >= rect.y + rect.height - 0.5,
        `the text covers ${selector}`).toBe(true);
      }
      const picture = `tx-wait-${layout.name}-${wait}-${locale}`.replaceAll(' ', '-');
      const path = testInfo.outputPath(`${picture}.png`);
      await page.screenshot({ path });
      await testInfo.attach(picture, { path, contentType: 'image/png' });
      expect((await simState()).ptt_on).toBe(false);

      await layout.unkey(page);
      await expect(notice).toHaveCount(0);
      expect((await simState()).ptt_on).toBe(false);
    });
  });
}

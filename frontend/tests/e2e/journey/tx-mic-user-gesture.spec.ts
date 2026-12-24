import { expect, test, type Page } from '@playwright/test';
import { journeyPort, startJourneyServer, type JourneyServerHandle } from './server-process';
import { expectControlLink, simState, STATION_ORIGIN } from '../remote/station';

/**
 * MOR-5829, a measurement: does the page's transmit audio need a user gesture?
 *
 * Browsers start an AudioContext suspended until the user has clicked or typed
 * in the page. The rows read what the page's transmit capture does with and
 * without that, against the Core simulator (the station of the remote rows, as
 * in tx-mic-rx-hold.spec.ts). No radio, no transmission.
 *
 *  - `another client keys, the page is untouched`: the key comes over HTTP, as
 *    a CAT program's key comes from outside the page. Does the page send audio?
 *  - `the page keys itself without a user gesture`: a script presses the PTT.
 *  - `the page keys itself after a click`: the same press, made by the mouse.
 *
 * The gesture rows run under the policy of a desktop browser, given explicitly
 * because the headless shell has its own default, and once more under the
 * relaxed policy that an embedding app window may set.
 *
 * Every Playwright call that runs script in the page (evaluate, locators,
 * expect(locator)) counts as a user gesture. The rows without one therefore
 * touch the page only through goto and events: the probe reports through the
 * console. `userActivation` in each report proves that the row stayed clean.
 *
 * The outcome without a gesture is printed (`[mic-gesture]`) and attached, not
 * asserted: this row exists to find it out.
 */

const MIC_ARGS = ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream', '--mute-audio'];
const PROBE = '__MIC_GESTURE__';
const MSG_TYPE_AUDIO_TX = 0x11;

/** One report of the in-page probe, once a second. */
interface ProbeReport {
  /** `navigator.userActivation.hasBeenActive`. */
  userActivation: boolean;
  /** A bare context made at page load: `suspended` while the policy blocks audio. */
  controlContext: string;
  /** The page's own contexts, in the order they were made. */
  contexts: string[];
  /** Texts of the notices shown so far. */
  toasts: string[];
  /** The PTT was pressed. */
  pressed: boolean;
}

/** What Node saw of the page, without running anything in it. */
interface Seen {
  reports: ProbeReport[];
  /** Text frames the page sent on its audio sockets, by type and direction. */
  audioMessages: string[];
  /** `context_state` of the page's own transmit input report. */
  inputContextState: string | null;
  txFrames: number;
  /** Notification codes the station sent to the page. */
  notifications: string[];
}

function watch(page: Page): Seen {
  const seen: Seen = { reports: [], audioMessages: [], inputContextState: null, txFrames: 0, notifications: [] };
  page.on('console', (message) => {
    const text = message.text();
    if (text.startsWith(PROBE)) seen.reports.push(JSON.parse(text.slice(PROBE.length)) as ProbeReport);
  });
  page.on('websocket', (socket) => {
    const { pathname } = new URL(socket.url());
    if (pathname === '/api/v1/audio') {
      socket.on('framesent', ({ payload }) => {
        if (typeof payload !== 'string') {
          if (payload[0] === MSG_TYPE_AUDIO_TX) seen.txFrames += 1;
          return;
        }
        const message = JSON.parse(payload) as { type?: string; direction?: string; context_state?: string | null };
        if (message.type === 'audio_tx_input') seen.inputContextState = message.context_state ?? null;
        if (message.type === 'audio_start' || message.type === 'audio_stop') {
          seen.audioMessages.push(`${message.type} ${message.direction ?? ''}`);
        }
      });
    } else if (pathname === '/api/v1/ws') {
      socket.on('framereceived', ({ payload }) => {
        if (typeof payload !== 'string') return;
        const message = JSON.parse(payload) as { type?: string; code?: string };
        if (message.type === 'notification' && message.code) seen.notifications.push(message.code);
      });
    }
  });
  return seen;
}

/** Report once a second; with `press`, press the PTT from script when it is ready. */
async function installProbe(page: Page, press: boolean): Promise<void> {
  await page.addInitScript(([prefix, pressFromScript]) => {
    const NativeAudioContext = window.AudioContext;
    const control = new NativeAudioContext();
    const contexts: AudioContext[] = [];
    window.AudioContext = new Proxy(NativeAudioContext, {
      construct(target, args: ConstructorParameters<typeof AudioContext>) {
        const context = new target(...args);
        contexts.push(context);
        return context;
      },
    });
    const toasts: string[] = [];
    let pressed = false;
    const keyOf = () => document.querySelector<HTMLButtonElement>('[data-testid="rx-tx-key"]');
    document.addEventListener('click', (event) => {
      const key = keyOf();
      if (key && event.target instanceof Node && key.contains(event.target)) pressed = true;
    }, true);
    setInterval(() => {
      for (const node of document.querySelectorAll('.toast .toast-msg')) {
        const text = node.textContent?.trim() ?? '';
        if (text && !toasts.includes(text)) toasts.push(text);
      }
      const key = keyOf();
      if (pressFromScript && !pressed && key && !key.disabled) {
        // An untrusted event: it runs the handler and is no user gesture.
        key.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
      }
    }, 100);
    setInterval(() => {
      console.log(prefix + JSON.stringify({
        userActivation: navigator.userActivation.hasBeenActive,
        controlContext: control.state,
        contexts: contexts.map((context) => context.state),
        toasts,
        pressed,
      }));
    }, 1000);
  }, [PROBE, press] as const);
}

const latest = (seen: Seen): ProbeReport | undefined => seen.reports.at(-1);

/** Let `count` more seconds pass, counted by the page's own reports. */
async function moreReports(seen: Seen, count: number): Promise<void> {
  const from = seen.reports.length;
  await expect.poll(() => seen.reports.length - from, { timeout: 30_000 }).toBeGreaterThanOrEqual(count);
}

async function stationCommand(operation: 'transmit_on' | 'force_off'): Promise<void> {
  const response = await fetch(`${STATION_ORIGIN}/api/v1/managed-transmit/command`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ operation }),
  });
  expect(response.ok, `${operation} answered ${response.status}: ${await response.text()}`).toBe(true);
}

/** Let the transmission run, end it from the station side, and record everything seen. */
async function measure(row: string, seen: Seen, keyedBefore: number) {
  await moreReports(seen, 3);
  const during = latest(seen);
  const framesDuring = seen.txFrames;
  await stationCommand('force_off');
  await expect.poll(async () => (await simState()).ptt_on).toBe(false);
  await moreReports(seen, 3);
  const sim = await simState();
  const result = {
    row,
    keyed: sim.ptt_transitions.filter(([, on]) => on).length > keyedBefore,
    inputContextState: seen.inputContextState,
    contextsDuring: during?.contexts ?? [],
    framesDuring,
    framesAtTheRadio: sim.tx_audio_signal_frames,
    audioMessages: seen.audioMessages,
    toasts: latest(seen)?.toasts ?? [],
    notifications: seen.notifications,
    userActivation: latest(seen)?.userActivation,
    controlContext: during?.controlContext,
  };
  console.log(`[mic-gesture] ${JSON.stringify(result)}`);
  await test.info().attach('mic-gesture.json', {
    body: JSON.stringify(result, null, 2), contentType: 'application/json',
  });
  return result;
}

const keyCount = async () => (await simState()).ptt_transitions.filter(([, on]) => on).length;

let station: JourneyServerHandle;
// One station per row: the count of audio frames at the radio starts from zero.
test.beforeEach(async () => {
  station = await startJourneyServer(journeyPort(18780), null, [], 'tests/e2e/remote_web_server.py');
});
test.afterEach(async () => {
  await station?.kill();
});

async function openUntouched(page: Page): Promise<void> {
  await page.goto(`${STATION_ORIGIN}/?ui=v2`, { waitUntil: 'domcontentloaded' });
  await expectControlLink();
}

const POLICIES = [
  { name: 'desktop browser policy', flag: 'document-user-activation-required', blocks: true },
  { name: 'relaxed app-window policy', flag: 'no-user-gesture-required', blocks: false },
] as const;

for (const policy of POLICIES) {
  const row = test.extend({
    launchOptions: { args: [...MIC_ARGS, `--autoplay-policy=${policy.flag}`] },
  });
  row.describe(`microphone and user gesture, ${policy.name}`, () => {
    row.use({ permissions: ['microphone'], viewport: { width: 1728, height: 1200 } });

    row('another client keys, the page is untouched', async ({ page }) => {
      const seen = watch(page);
      await installProbe(page, false);
      await openUntouched(page);
      await moreReports(seen, 1);
      const keyedBefore = await keyCount();

      await stationCommand('transmit_on');
      await expect.poll(async () => (await simState()).ptt_on).toBe(true);
      const result = await measure(`${policy.name}: another client keys`, seen, keyedBefore);

      expect(result.userActivation).toBe(false);
      expect(result.keyed).toBe(true);
      // The page opens its microphone for its own key only.
      expect(result.audioMessages).not.toContain('audio_start tx');
      expect(result.framesDuring).toBe(0);
    });

    row('the page keys itself without a user gesture', async ({ page }) => {
      const seen = watch(page);
      const keyedBefore = await keyCount();
      await installProbe(page, true);
      await openUntouched(page);
      await expect.poll(() => latest(seen)?.pressed, { timeout: 30_000 }).toBe(true);
      const result = await measure(`${policy.name}: no gesture`, seen, keyedBefore);

      // The row is only worth reading when it stayed clean and the policy held.
      expect(result.userActivation).toBe(false);
      expect(result.controlContext).toBe(policy.blocks ? 'suspended' : 'running');
    });

    row('the page keys itself after a click', async ({ page }) => {
      const seen = watch(page);
      const keyedBefore = await keyCount();
      await installProbe(page, false);
      await openUntouched(page);
      await page.getByTestId('rx-tx-key').click({ timeout: 10_000 });
      await expect.poll(() => latest(seen)?.pressed).toBe(true);
      const result = await measure(`${policy.name}: click`, seen, keyedBefore);

      expect(result.userActivation).toBe(true);
      expect(result.keyed).toBe(true);
      expect(result.framesDuring).toBeGreaterThan(0);
    });
  });
}

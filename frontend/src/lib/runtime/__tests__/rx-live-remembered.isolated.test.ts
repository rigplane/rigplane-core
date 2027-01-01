/**
 * MOR-6872: the listening choice — LIVE or RADIO — is remembered per radio on
 * this computer and restored once when the session is ready.
 *
 * Real FrontendRuntime, resource demand, control WsChannel, stores and
 * AudioManager (the harness of rx-live-after-radio-return.isolated.test.ts).
 * Faked: the two sockets, the capabilities request, the controller client and
 * the audio player/microphone. A restart is a new page: fresh modules over the
 * same localStorage.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MockWebSocket, instances } from '../../transport/__tests__/support/fake-ws-backend';

const station = vi.hoisted(() => ({ model: 'TEST', audio: true, remote: '', generation: 0 }));
const mic = vi.hoisted(() => ({ started: 0 }));

vi.mock('$lib/audio/rx-player', () => ({
  RxPlayer: class {
    start = vi.fn();
    stop = vi.fn();
    flush = vi.fn();
    feed = vi.fn();
    setJitterBounds = vi.fn();
    diagnosticSnapshot = vi.fn(() => null);
    stats = vi.fn(() => ({ underruns: 0, bufferDepthMs: 0, droppedFrames: 0 }));
    getStats = vi.fn(() => ({ underruns: 0, bufferDepthMs: 0, droppedFrames: 0 }));
    setFocus = vi.fn();
    setSplitStereo = vi.fn();
    setChannelGainDb = vi.fn();
    setRxNoiseSuppression = vi.fn();
    get focus() { return 'main'; }
    get splitStereo() { return false; }
    get mainGainDb() { return 0; }
    get subGainDb() { return 0; }
    set volume(_value: number) {}
  },
}));

vi.mock('$lib/audio/tx-mic', () => ({
  TxMic: class {
    start = vi.fn(() => { mic.started += 1; });
    stop = vi.fn();
    applyServerCodec = vi.fn(() => ({ switched: false, error: null }));
    get active() { return false; }
    get codec() { return null; }
    get lastCaptureFailureCategory() { return null; }
    static supported() { return true; }
  },
}));

vi.mock('$lib/transport/controller-client', async (original) => {
  const unsubscribe = () => () => {};
  const facts: Record<string, unknown> = {
    remote: false, sessionMode: false, active: true, epoch: 1, session: false,
    role: 'primary',
    prepare: async () => {}, waitForPrimary: async () => {}, release: async () => {},
    recover: async () => false, current: () => true, valid: () => true,
    protocols: () => [] as string[],
  };
  return {
    ...await original<typeof import('$lib/transport/controller-client')>(),
    // Local page without a controller grant: listeners never fire, actions do nothing.
    controllerClient: new Proxy(facts, {
      get: (target, key: string) => key in target ? target[key]
        : key.startsWith('on') ? unsubscribe : () => {},
    }),
  };
});

vi.mock('$lib/transport/http-client', async (original) => ({
  ...await original<typeof import('$lib/transport/http-client')>(),
  fetchInfo: vi.fn(async () => ({})),
  fetchCapabilities: vi.fn(async () => ({
    model: station.model, scope: false, audio: station.audio, tx: false, capabilities: station.audio ? ['audio'] : [],
    ...(station.remote ? { remoteStation: station.remote } : {}),
    receivers: 1, vfoScheme: 'single', freqRanges: [], modes: [], filters: [],
    audioConfig: { sampleRate: 48_000, channels: 1, codecs: [] },
    webrtc: { available: false, enabled: false }, txBands: null,
    stateContractVersion: 1, providerGeneration: station.generation,
  })),
}));

vi.mock('$lib/media/media-session', () => ({
  initMediaSession: vi.fn(),
  destroyMediaSession: vi.fn(),
}));

/** The report's radio: on its own speaker it is already at AF 0. */
const receiver = {
  freqHz: 14_074_000, mode: 'USB', filter: 1, dataMode: 0, sMeter: 0, att: 0,
  preamp: 0, nb: false, nr: false, afLevel: 0, rfGain: 128, squelch: 0,
};

let revision = 0;
/** The server's monitor MUTE (MOR-2583), when the station says it is on. */
let serverMute: { on: boolean; savedAf: { main: number } } | null = null;

/** The connect-time radio identity the server reports (MOR-3071). */
let identity: {
  status: string; expectedModel: string | null; answeredModel: string | null; answeredId: string | null;
} | null = null;

function sendState(
  socket: MockWebSocket, radioReady: boolean, rigConnected = radioReady, controlConnected = true,
): void {
  revision += 1;
  const stamp = {
    revision, stateRevision: revision, freshnessRevision: revision,
    healthRevision: revision, observationSeq: revision,
    stateContractVersion: 1, providerGeneration: station.generation,
  };
  socket.simulateMessage(JSON.stringify({
    type: 'state_update',
    data: {
      type: 'full', ...stamp,
      data: {
        ...stamp, updatedAt: '2026-12-27T00:00:00Z', active: 'MAIN', ptt: false,
        split: false, dualWatch: false, tunerStatus: 0, main: receiver, sub: receiver,
        txTarget: { status: 'unknown', reason: 'not-observed' },
        connection: {
          rigConnected, radioReady, controlConnected,
          ...(identity ? { identity } : {}),
        },
        ...(serverMute ? { monitorMute: serverMute } : {}),
      },
    },
  }));
}

const settle = () => vi.advanceTimersByTimeAsync(20);
const audios = () => instances.filter((socket) => socket.url.includes('/api/v1/audio'));
/** The control socket the page is speaking on. */
const control = () => instances.find((socket) => socket.url.includes('/api/v1/ws')
  && socket.readyState === MockWebSocket.OPEN)!;
const rxCommands = (type: 'audio_start' | 'audio_stop') => audios().flatMap((socket) => socket.sent)
  .filter((raw) => raw.includes(`"${type}"`) && raw.includes('"direction":"rx"')).length;
const rxStarts = () => rxCommands('audio_start');

/** Everything the page sent that no listening choice ever sends: transmit
 *  audio, PTT, or a write of the radio's AF. */
const radioWrites = () => instances.flatMap((socket) => socket.sent).filter(
  (raw) => /"direction":"tx"|"name":"(ptt[^"]*|transmit[^"]*|set_af_level[^"]*)"/.test(raw));

/** The control commands of one name the page sent, as framed on the wire. */
const commands = (name: string) => instances.flatMap((socket) => socket.sent)
  .filter((raw) => raw.includes(`"name":"${name}"`));

/** Let every new socket of the page connect, as a reachable station would. */
async function openPending(radioReady = true): Promise<void> {
  for (const socket of [...instances]) {
    if (socket.readyState !== MockWebSocket.CONNECTING) continue;
    socket.simulateOpen();
    if (socket.url.includes('/api/v1/ws')) sendState(socket, radioReady);
  }
  await settle();
}

/** The control socket answers first; the audio socket it makes follows. */
async function stationUp(radioReady = true): Promise<void> {
  await openPending(radioReady);
  await openPending(radioReady);
}

async function radioReturns(updates = 1): Promise<void> {
  for (let i = 0; i < updates; i += 1) {
    sendState(control(), true);
    await settle();
  }
  await vi.advanceTimersByTimeAsync(10_000);
  await stationUp();
}

type MonitorChoice = 'live' | 'local' | 'mute';

interface Page {
  runtime: typeof import('../frontend-runtime')['runtime'];
  audioManager: typeof import('$lib/audio/audio-manager')['audioManager'];
  /** The operator's choice, through the one handler every control uses. */
  choose: (mode: MonitorChoice) => void;
}

describe('MOR-6872 the listening choice is remembered per radio and restored once', () => {
  let originalWebSocket: typeof WebSocket;
  let cleanups: Array<() => Promise<void>>;
  let stopWatchingToasts: (() => void) | undefined;
  const visibleToasts = new Set<string>();

  beforeEach(() => {
    visibleToasts.clear();
    mic.started = 0;
    instances.length = 0;
    revision = 0;
    serverMute = null;
    identity = null;
    station.model = 'TEST';
    station.audio = true;
    station.generation = 0;
    station.remote = '';
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the fake socket as the global WebSocket
    globalThis.WebSocket = MockWebSocket;
    localStorage.clear();
    vi.useFakeTimers();
    cleanups = [];
  });

  afterEach(async () => {
    stopWatchingToasts?.();
    stopWatchingToasts = undefined;
    for (const done of cleanups) await done();
    cleanups = [];
    vi.useRealTimers();
    globalThis.WebSocket = originalWebSocket;
  });

  /** Open the page as this computer's browser would: fresh modules over the
   *  same localStorage, then the station answers. */
  async function openPage(radioReady = true): Promise<Page> {
    vi.resetModules();
    instances.length = 0;
    const { runtime } = await import('../frontend-runtime');
    const { audioManager } = await import('$lib/audio/audio-manager');
    const { makeRxAudioHandlers } = await import('../commands/panel-commands');
    const { onMessage } = await import('$lib/transport/ws-client');
    stopWatchingToasts?.();
    stopWatchingToasts = onMessage((message) => {
      if (message.type === 'notification' && message.code) visibleToasts.add(message.code);
    }, (codes) => {
      for (const code of codes) visibleToasts.delete(code);
    });
    const done = await runtime.bootstrap();
    cleanups.push(done);
    await stationUp(radioReady);
    return {
      runtime, audioManager,
      choose: (mode) => makeRxAudioHandlers().onMonitorModeChange(mode),
    };
  }

  /** Quit the app: the page's own teardown. */
  async function quit(page: Page): Promise<void> {
    await cleanups[cleanups.length - 1]!();
    expect(page.runtime.rxEnabled).toBe(false);
  }

  const choiceOf = (model: string, place = 'local') => localStorage.getItem(`icom.audio.monitor:${place}:${model}`);

  it('restores the remembered LIVE choice on a restart, once, and sends nothing a LIVE choice would not', async () => {
    // Left listening on LIVE.
    const first = await openPage();
    first.choose('live');
    await settle();
    await stationUp();
    expect(first.runtime.rxEnabled).toBe(true);
    expect(choiceOf('TEST')).toBe('live');
    await quit(first);

    // Reopen: LIVE is back on its own.
    const again = await openPage();
    expect(again.runtime.rxEnabled).toBe(true);
    expect(rxStarts()).toBe(1);
    // Nothing the operator did not choose: no transmit audio, no PTT, no
    // microphone, no AF write, and — the server never said MUTE — no unmute.
    expect(again.audioManager.txEnabled).toBe(false);
    expect(mic.started).toBe(0);
    expect(radioWrites()).toEqual([]);
    expect(commands('set_monitor_mute')).toEqual([]);
    expect([...visibleToasts]).toEqual([]);

    // Once per session, not once per state message.
    await radioReturns(3);
    expect(rxStarts()).toBe(1);
    expect(again.runtime.rxEnabled).toBe(true);

    // The operator's later choice stays the operator's.
    again.choose('local');
    await settle();
    expect(again.runtime.rxEnabled).toBe(false);
    await radioReturns(3);
    expect(again.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(1);
  });

  it('does not restore LIVE over a server-muted monitor, and sends nothing', async () => {
    localStorage.setItem('icom.audio.monitor:TEST', 'live');
    serverMute = { on: true, savedAf: { main: 50 / 255 } };

    // A MUTE that arrived from another browser must survive the restore: no
    // LIVE start and, above all, no unmute sent over another operator's choice.
    const page = await openPage();

    expect(page.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(0);
    expect(audios()).toHaveLength(0);
    expect(commands('set_monitor_mute')).toEqual([]);
    expect(radioWrites()).toEqual([]);
    expect(mic.started).toBe(0);
    await quit(page);
  });

  it("restores the new radio's remembered LIVE after an in-tab switch to it", async () => {
    localStorage.setItem('icom.audio.monitor:TEST', 'live');
    localStorage.setItem('icom.audio.monitor:OTHER', 'live');
    const page = await openPage();
    expect(page.runtime.rxEnabled).toBe(true);
    expect(rxStarts()).toBe(1);

    // The operator leaves TEST at RADIO; the server side then switches to the
    // other radio in the same tab. Its own remembered LIVE comes back on its
    // own — the first radio must not consume the once-only restore for both.
    page.choose('local');
    await settle();
    expect(choiceOf('TEST')).toBe('radio');
    const { setCapabilities, getCapabilities } = await import('$lib/stores/capabilities.svelte');
    setCapabilities({ ...getCapabilities()!, model: 'OTHER' });
    sendState(control(), true);
    await settle();
    // Leaving TEST at RADIO closed its audio socket, so the restore's start
    // connects a fresh one — let it open, as `stationUp` does on page load,
    // before counting the second start.
    await openPending();

    expect(page.runtime.rxEnabled).toBe(true);
    expect(rxStarts()).toBe(2);
    expect(radioWrites()).toEqual([]);
    await quit(page);
  });

  it('choosing LIVE by hand still unmutes a server-muted monitor', async () => {
    serverMute = { on: true, savedAf: { main: 50 / 255 } };
    const page = await openPage();
    page.choose('live');
    await settle();
    expect(page.runtime.rxEnabled).toBe(true);
    expect(commands('set_monitor_mute')).toEqual([expect.stringContaining('"on":false')]);
    await quit(page);
  });

  it('keys the remembered choice by model, not by the connect-time identity', async () => {
    localStorage.setItem('icom.audio.monitor:TEST', 'live');
    // The link answers a native id for another model: the choice still
    // follows the capabilities model, which is what the key is built from.
    identity = {
      status: 'identity_mismatch', expectedModel: 'TEST', answeredModel: 'FTX-1', answeredId: '99',
    };
    const page = await openPage();
    expect(page.runtime.rxEnabled).toBe(true);
    expect(rxStarts()).toBe(1);
    await quit(page);
  });

  it('keeps RADIO when RADIO was the last choice, and for a radio never listened to here', async () => {
    const first = await openPage();
    first.choose('local');
    await settle();
    expect(choiceOf('TEST')).toBe('radio');
    await quit(first);

    const again = await openPage();
    expect(again.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(0);
    expect(audios()).toHaveLength(0);
    await quit(again);

    // A radio without an entry starts at RADIO, and nothing is written for it
    // until the operator chooses.
    localStorage.clear();
    const never = await openPage();
    expect(never.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(0);
    expect(choiceOf('TEST')).toBeNull();
  });

  it('does not bring LIVE back when the operator left on MUTE', async () => {
    const first = await openPage();
    first.choose('live');
    await settle();
    await stationUp();
    first.choose('mute');
    await settle();
    expect(choiceOf('TEST')).toBe('mute');
    await quit(first);

    const again = await openPage();
    expect(again.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(0);
    expect(commands('set_monitor_mute')).toEqual([]);
  });

  it('two radios keep their own choice', async () => {
    station.model = 'IC-705';
    const icom = await openPage();
    icom.choose('live');
    await settle();
    await stationUp();
    await quit(icom);

    // The other radio was never listened to here: it starts at RADIO.
    station.model = 'FTX-1';
    const yaesu = await openPage();
    expect(yaesu.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(0);
    yaesu.choose('live');
    await settle();
    await stationUp();
    await quit(yaesu);

    // Back on the first radio: its own choice, then changed there only.
    station.model = 'IC-705';
    const icomAgain = await openPage();
    expect(icomAgain.runtime.rxEnabled).toBe(true);
    expect(rxStarts()).toBe(1);
    icomAgain.choose('local');
    await settle();
    await quit(icomAgain);

    const icomOnRadio = await openPage();
    expect(icomOnRadio.runtime.rxEnabled).toBe(false);
    await quit(icomOnRadio);

    station.model = 'FTX-1';
    const yaesuAgain = await openPage();
    expect(yaesuAgain.runtime.rxEnabled).toBe(true);
    await quit(yaesuAgain);
    expect(choiceOf('IC-705')).toBe('radio');
    expect(choiceOf('FTX-1')).toBe('live');
  });

  it('waits for the radio and asks once when it is ready, without reporting a press nobody made', async () => {
    localStorage.setItem('icom.audio.monitor:TEST', 'live');

    // The station answers before the radio does.
    const page = await openPage(false);
    expect(page.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(0);
    expect(audios()).toHaveLength(0);

    await radioReturns(3);

    expect(rxStarts()).toBe(1);
    expect(page.runtime.rxEnabled).toBe(true);
    expect([...visibleToasts]).toEqual([]);
  });

  it('honours RADIO chosen while the radio is away over the remembered LIVE', async () => {
    localStorage.setItem('icom.audio.monitor:TEST', 'live');
    const page = await openPage(false);
    page.choose('local');
    await settle();
    expect(choiceOf('TEST')).toBe('radio');

    await radioReturns(3);

    expect(page.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(0);
  });

  it('keeps the operator where they were across a disconnect and reconnect in the same page', async () => {
    const page = await openPage();
    page.choose('live');
    await settle();
    await stationUp();
    expect(page.runtime.rxEnabled).toBe(true);

    await page.runtime.system.disconnect();
    expect(page.runtime.rxEnabled).toBe(false);
    page.runtime.system.connect();
    await stationUp();
    await settle();
    await openPending();
    expect(page.runtime.rxEnabled).toBe(true);
    expect(rxStarts()).toBe(2);

    // RADIO chosen afterwards is not undone by another reconnect.
    page.choose('local');
    await settle();
    expect(page.runtime.rxEnabled).toBe(false);
    await page.runtime.system.disconnect();
    page.runtime.system.connect();
    await stationUp();
    await settle();
    await openPending();
    expect(page.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(2);
  });

  /** The link drops for five seconds and the page gets a new session. */
  async function linkLost(): Promise<void> {
    for (const socket of instances.filter((open) => open.readyState === MockWebSocket.OPEN)) {
      socket.simulateClose(1006, '');
    }
    await vi.advanceTimersByTimeAsync(5_000);
    await stationUp();
    await vi.advanceTimersByTimeAsync(5_000);
    await stationUp();
  }

  it('starts LIVE by itself on a remote station nobody has chosen a mode for, and sends nothing a LIVE choice would not', async () => {
    station.remote = 'home';
    const page = await openPage();
    expect(page.runtime.rxEnabled).toBe(true);
    expect(rxStarts()).toBe(1);
    expect(radioWrites()).toEqual([]);
    expect(commands('set_monitor_mute')).toEqual([]);
    expect(mic.started).toBe(0);
    expect([...visibleToasts]).toEqual([]);
    // Nobody chose it, so nothing is remembered.
    expect(choiceOf('TEST', 'remote')).toBeNull();

    // RADIO ends it, and a later state message does not start it again.
    page.choose('local');
    await settle();
    await radioReturns(3);
    expect(page.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(1);
    await quit(page);
  });

  it.each(['local', 'mute'] as const)('keeps a remote station silent after %s was chosen there', async (mode) => {
    station.remote = 'home';
    const first = await openPage();
    first.choose(mode);
    await settle();
    await quit(first);

    const again = await openPage();
    expect(again.runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(0);
    await quit(again);
  });

  it('leaves a remote station alone that somebody muted, or that sends no audio', async () => {
    station.remote = 'home';
    serverMute = { on: true, savedAf: { main: 50 / 255 } };
    const muted = await openPage();
    expect(muted.runtime.rxEnabled).toBe(false);
    expect(commands('set_monitor_mute')).toEqual([]);
    await quit(muted);

    serverMute = null;
    station.audio = false;
    const silent = await openPage();
    expect(silent.runtime.rxEnabled).toBe(false);
    expect(audios()).toHaveLength(0);
    await quit(silent);
  });

  it('brings LIVE back after a lost link on a remote station, and never over a MUTE or RADIO pressed since', async () => {
    station.remote = 'home';
    const page = await openPage();
    const before = rxStarts();
    await linkLost();
    expect(page.runtime.rxEnabled).toBe(true);
    expect(rxStarts()).toBe(before + 1);

    for (const mode of ['mute', 'local'] as const) {
      page.choose(mode);
      await settle();
      const asked = rxStarts();
      await linkLost();
      expect(page.runtime.rxEnabled).toBe(false);
      expect(rxStarts()).toBe(asked);
    }
    await quit(page);
  });

  it.each([
    ['LIVE that started by itself ends', false, 'while the link was lost'],
    ['LIVE that started by itself ends', false, 'on the open link'],
    ['LIVE chosen by hand goes on, as it always did', true, 'while the link was lost'],
  ] as const)('%s (by hand: %s) when somebody else mutes the station %s', async (_what, byHand, when) => {
    station.remote = 'home';
    const page = await openPage();
    if (byHand) {
      page.choose('live');
      await settle();
    }
    const asked = rxStarts();
    serverMute = { on: true, savedAf: { main: 50 / 255 } };
    if (when === 'on the open link') await radioReturns(2);
    else await linkLost();
    expect(page.runtime.rxEnabled).toBe(byHand);
    if (!byHand) expect(rxStarts()).toBe(asked);
    expect(commands('set_monitor_mute')).toEqual([]);
    await quit(page);
  });

  it('starts LIVE on a remote station whose radio answers only after the link was lost once', async () => {
    station.remote = 'home';
    const page = await openPage(false);
    await linkLost();
    expect(page.runtime.rxEnabled).toBe(true);
    await quit(page);
  });

  describe('a page left open is served the same model at another station', () => {
    /** The next provider answers, on a new session or on the open socket. */
    async function nextStation(sameSocket: boolean, remote = 'club'): Promise<void> {
      Object.assign(station, { remote, generation: station.generation + 1 });
      if (!sameSocket) return linkLost();
      await radioReturns(2);
    }

    describe.each([[false, 'a new session'], [true, 'the open socket']] as const)('same socket %s: %s', (sameSocket) => {
      it('a LIVE that started by itself ends when somebody muted that station, and sends nothing', async () => {
        station.remote = 'home';
        const page = await openPage();
        expect(page.runtime.rxEnabled).toBe(true);
        serverMute = { on: true, savedAf: { main: 50 / 255 } };
        await nextStation(sameSocket);
        expect(page.runtime.rxEnabled).toBe(false);
        expect(commands('set_monitor_mute')).toEqual([]);

        // Back at the first station, which nobody muted.
        serverMute = null;
        await nextStation(sameSocket, 'home');
        expect(page.runtime.rxEnabled).toBe(true);
        await quit(page);
      });

      it('a station that was muted on the first visit is looked at again on the next', async () => {
        station.remote = 'home';
        serverMute = { on: true, savedAf: { main: 50 / 255 } };
        const page = await openPage();
        expect(page.runtime.rxEnabled).toBe(false);
        serverMute = null;
        await nextStation(sameSocket);
        await nextStation(sameSocket, 'home');
        expect(page.runtime.rxEnabled).toBe(true);
        page.choose('local');
        await settle();
        await nextStation(sameSocket);
        await nextStation(sameSocket, 'home');
        expect(page.runtime.rxEnabled).toBe(false);
        await quit(page);
      });

      it('it starts there as on any station nobody has chosen a mode for', async () => {
        station.remote = 'home';
        const page = await openPage();
        await nextStation(sameSocket);
        expect(page.runtime.rxEnabled).toBe(true);
        await quit(page);
      });

      it('LIVE chosen by hand goes on, as it always did', async () => {
        station.remote = 'home';
        const page = await openPage();
        page.choose('live');
        await settle();
        serverMute = { on: true, savedAf: { main: 50 / 255 } };
        await nextStation(sameSocket);
        expect(page.runtime.rxEnabled).toBe(true);
        await quit(page);
      });
    });
  });

  describe('a page left open is served a radio on this computer', () => {
    it.each(['TEST', 'OTHER'])('a LIVE that started by itself ends with its station (%s)', async (model) => {
      station.remote = 'home';
      const page = await openPage();
      expect(page.runtime.rxEnabled).toBe(true);
      Object.assign(station, { remote: '', model });
      await linkLost();
      expect(page.runtime.rxEnabled).toBe(false);
      await quit(page);
    });

    it('LIVE chosen by hand goes on, as it always did', async () => {
      station.remote = 'home';
      const page = await openPage();
      page.choose('live');
      await settle();
      Object.assign(station, { remote: '', model: 'OTHER' });
      await linkLost();
      expect(page.runtime.rxEnabled).toBe(true);
      await quit(page);
    });

    it('nothing starts when the station never answered', async () => {
      station.remote = 'home';
      const page = await openPage(false);
      Object.assign(station, { remote: '', model: 'OTHER' });
      await linkLost();
      expect(page.runtime.rxEnabled).toBe(false);
      expect(rxStarts()).toBe(0);
      await quit(page);
    });

    it('the RADIO remembered for it is not overruled by the LIVE of the station', async () => {
      localStorage.setItem('icom.audio.monitor:remote:TEST', 'live');
      localStorage.setItem('icom.audio.monitor:local:TEST', 'radio');
      station.remote = 'home';
      const page = await openPage(false);
      station.remote = '';
      await linkLost();
      expect(page.runtime.rxEnabled).toBe(false);
      await quit(page);
    });
  });
});

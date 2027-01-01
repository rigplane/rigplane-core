/**
 * MOR-6056 / MOR-6695 / MOR-6717: LIVE receive audio across radio outages.
 *
 * Real FrontendRuntime, resource demand, control WsChannel, stores and
 * AudioManager. Faked: the two sockets, the capabilities request, the
 * controller client and the audio player/microphone.
 *
 * Reopen attempts publish new provider generations before the radio is ready.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MockWebSocket, instances } from '../../transport/__tests__/support/fake-ws-backend';
import { AUDIO_HEADER_SIZE, CODEC_PCM16, FRAME_DURATION_MS, MSG_TYPE_RX, SAMPLE_RATE } from '../../audio/constants';

const station = vi.hoisted(() => ({ generation: 0 }));
// MOR-7168: the fake mirrors RxPlayer.kept — true from a kept stop until the
// next start or a closing stop (mockClear keeps these implementations).
const keptByPlayer = vi.hoisted(() => new WeakMap<object, boolean>());

vi.mock('$lib/audio/rx-player', () => ({
  RxPlayer: class {
    start = vi.fn((): void => { keptByPlayer.set(this, false); });
    stop = vi.fn((options?: { keepContext?: boolean }): void => {
      keptByPlayer.set(this, options?.keepContext === true);
    });
    get kept(): boolean { return keptByPlayer.get(this) ?? false; }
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
    start = vi.fn();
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
    model: 'TEST', scope: false, audio: true, tx: false, capabilities: ['audio'],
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

const receiver = {
  freqHz: 14_074_000, mode: 'USB', filter: 1, dataMode: 0, sMeter: 0, att: 0,
  preamp: 0, nb: false, nr: false, afLevel: 128, rfGain: 128, squelch: 0,
};

let revision = 0;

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
        ...stamp, updatedAt: '2026-12-25T00:00:00Z', active: 'MAIN', ptt: false,
        split: false, dualWatch: false, tunerStatus: 0, main: receiver, sub: receiver,
        txTarget: { status: 'unknown', reason: 'not-observed' },
        connection: { rigConnected, radioReady, controlConnected },
      },
    },
  }));
}

const settle = () => vi.advanceTimersByTimeAsync(20);
const controls = () => instances.filter((socket) => socket.url.includes('/api/v1/ws'));
const control = () => controls()[controls().length - 1]!;
const audios = () => instances.filter((socket) => socket.url.includes('/api/v1/audio'));
const audio = () => audios()[audios().length - 1]!;
const rxCommands = (type: 'audio_start' | 'audio_stop') => audios().flatMap((socket) => socket.sent)
  .filter((raw) => raw.includes(`"${type}"`) && raw.includes('"direction":"rx"')).length;
const rxStarts = () => rxCommands('audio_start');

/** Let every new socket of the page connect, as a reachable station would. */
async function openPending(): Promise<void> {
  for (const socket of [...instances]) {
    if (socket.readyState !== MockWebSocket.CONNECTING) continue;
    socket.simulateOpen();
    if (socket.url.includes('/api/v1/ws')) sendState(socket, true);
  }
  await settle();
}

function refuse(socket: MockWebSocket, reason = 'other'): void {
  socket.simulateMessage(JSON.stringify({
    type: 'error',
    message: 'audio_start: RX audio failed to start: Radio not connected',
    reason,
  }));
}

const RADIO_NOT_CONNECTED_TOAST = 'rxAudioRadioNotConnected';

function sendAudioFormat(socket: MockWebSocket): void {
  socket.simulateMessage(JSON.stringify({
    type: 'audio_format', codec: 'pcm16', sample_rate: SAMPLE_RATE, channels: 1,
  }));
}

function sendRxAudio(socket: MockWebSocket): void {
  const frame = new ArrayBuffer(AUDIO_HEADER_SIZE + 2);
  const header = new DataView(frame);
  header.setUint8(0, MSG_TYPE_RX);
  header.setUint8(1, CODEC_PCM16);
  header.setUint16(4, SAMPLE_RATE / 100, true);
  header.setUint8(6, 1);
  header.setUint8(7, FRAME_DURATION_MS);
  header.setInt16(AUDIO_HEADER_SIZE, 1, true);
  socket.simulateMessage(frame);
}

/** Anything the page sent that could key the radio or open transmit audio. */
const transmitFrames = () => instances.flatMap((socket) => socket.sent).filter(
  (raw) => /"direction":"tx"|"name":"(ptt|transmit)/.test(raw));

describe('LIVE receive audio across a radio power cycle', () => {
  let originalWebSocket: typeof WebSocket;
  let cleanup: (() => Promise<void>) | null = null;
  let stopWatchingToasts: (() => void) | undefined;
  const visibleToasts = new Set<string>();

  beforeEach(() => {
    visibleToasts.clear();
    instances.length = 0;
    revision = 0;
    station.generation = 0;
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the fake socket as the global WebSocket
    globalThis.WebSocket = MockWebSocket;
    // MOR-6872: a LIVE choice through the handlers is remembered per radio;
    // each case starts without one.
    localStorage.clear();
    vi.useFakeTimers();
    vi.resetModules();
  });

  afterEach(async () => {
    stopWatchingToasts?.();
    stopWatchingToasts = undefined;
    await cleanup?.();
    cleanup = null;
    vi.useRealTimers();
    globalThis.WebSocket = originalWebSocket;
  });

  async function listening() {
    const { runtime } = await import('../frontend-runtime');
    cleanup = await runtime.bootstrap();
    await openPending();
    runtime.setRxLive(true);
    await settle();
    await openPending();
    expect(rxStarts()).toBe(1);
    expect(runtime.rxEnabled).toBe(true);
    return runtime;
  }

  /** The successful reopen attempt: new generation first, the port opens later. */
  async function attemptStarts(radioReady = false): Promise<void> {
    station.generation += 1;
    sendState(control(), radioReady);
    await settle();
    await openPending();
  }

  async function radioReturns(updates = 1): Promise<void> {
    for (let i = 0; i < updates; i += 1) {
      sendState(control(), true);
      await settle();
    }
    await vi.advanceTimersByTimeAsync(10_000);
    await openPending();
  }

  async function watchToasts(): Promise<void> {
    const { onMessage } = await import('$lib/transport/ws-client');
    stopWatchingToasts = onMessage((message) => {
      if (message.type === 'notification' && message.code) visibleToasts.add(message.code);
    }, (codes) => {
      for (const code of codes) visibleToasts.delete(code);
    });
  }

  it('asks again when the radio is back on a control socket that stayed open', async () => {
    const runtime = await listening();
    const asked = rxStarts();
    await attemptStarts();
    expect(rxStarts()).toBe(asked);

    await radioReturns(3);

    expect(rxStarts()).toBe(asked + 1);
    expect(runtime.rxEnabled).toBe(true);
  });

  it('asks again when the refusal arrives after the radio is already back', async () => {
    const runtime = await listening();
    await attemptStarts();
    expect(rxStarts()).toBe(1);
    runtime.setRxLive(true);
    await openPending();
    const asked = rxStarts();
    expect(asked).toBe(2);
    await radioReturns();
    refuse(audio());
    await settle();
    await openPending();

    expect(rxStarts()).toBe(asked + 1);
    expect(runtime.rxEnabled).toBe(true);
  });

  it('asks again when the refused start came from the audio socket reconnecting', async () => {
    const runtime = await listening();
    sendState(control(), false);
    await settle();
    audio().simulateClose(1006, '');
    await vi.advanceTimersByTimeAsync(3_000);
    await openPending();
    refuse(audio());
    await settle();
    const asked = rxStarts();

    await radioReturns();

    expect(rxStarts()).toBe(asked + 1);
    expect(runtime.rxEnabled).toBe(true);
  });

  it('waits through the IC-705 LAN outage and starts RX once when the radio is ready', async () => {
    await watchToasts();
    const runtime = await listening();
    sendRxAudio(audio());
    const socket = control();
    socket.answersPings = true;
    const outageStart = Date.now();

    for (const offset of [0, 28, 38, 40, 50, 54, 64, 72, 82, 98, 108, 140]) {
      await vi.advanceTimersByTimeAsync(outageStart + offset * 1000 - Date.now());
      station.generation += 1;
      sendState(socket, false, false, false);
      await settle();
      expect(runtime.state?.providerGeneration).toBe(station.generation);
      expect(runtime.state?.connection?.controlConnected).toBe(false);
      sendState(socket, false, false, true);
      await settle();
      await openPending();
      expect(runtime.state?.connection?.controlConnected).toBe(true);
      expect(rxStarts()).toBe(1);
      expect(rxCommands('audio_stop')).toBe(1);
      expect(runtime.rxEnabled).toBe(false);
      expect([...visibleToasts]).toEqual([]);
    }

    await vi.advanceTimersByTimeAsync(outageStart + 141_000 - Date.now());
    await radioReturns(3);
    expect(control()).toBe(socket);
    expect(rxStarts()).toBe(2);
    expect(rxCommands('audio_stop')).toBe(1);
    expect(runtime.rxEnabled).toBe(true);
    expect([...visibleToasts]).toEqual([]);
    sendRxAudio(audio());
    expect([...visibleToasts]).toEqual([]);
  });

  it('resumes when ready is committed in the same turn as capabilities', async () => {
    await watchToasts();
    const runtime = await listening();
    const { presentationResources } = await import('../frontend-runtime');
    const { subscribeRadioState } = await import('$lib/stores/radio.svelte');
    const resourcesAtReady: ReturnType<typeof presentationResources.snapshot>[] = [];
    const stop = subscribeRadioState((state) => {
      if (state?.providerGeneration === 1 && state.connection?.radioReady === true) {
        resourcesAtReady.push(presentationResources.snapshot('rx-audio'));
      }
    });
    try {
      await attemptStarts(true);
      expect(resourcesAtReady).toMatchObject([{ health: 'starting', activeHandle: undefined }]);
      expect(rxStarts()).toBe(2);
      expect(runtime.rxEnabled).toBe(true);
      expect([...visibleToasts]).toEqual([]);
    } finally {
      stop();
    }
  });

  it('keeps two network refusals quiet before and after a ready state', async () => {
    await watchToasts();
    const runtime = await listening();
    sendRxAudio(audio());
    sendState(control(), false, true);
    await settle();
    audio().simulateClose(1006, '');
    await vi.advanceTimersByTimeAsync(3_000);
    await openPending();

    refuse(audio(), 'radio_not_connected');
    await settle();
    expect(runtime.rxEnabled).toBe(false);
    expect([...visibleToasts]).toEqual([]);

    await radioReturns();
    expect(runtime.rxEnabled).toBe(true);
    // The link drops and returns again while the refusal is in flight.
    sendState(control(), false, true);
    sendState(control(), true);
    refuse(audio(), 'radio_not_connected');
    expect(runtime.rxEnabled).toBe(false);
    expect([...visibleToasts]).toEqual([]);

    await settle();
    await openPending();
    expect(runtime.rxEnabled).toBe(true);
    sendRxAudio(audio());
    expect([...visibleToasts]).toEqual([]);
  });

  it('sends a LIVE press during a deferred restart and shows its refusal', async () => {
    await watchToasts();
    const runtime = await listening();
    await attemptStarts();
    expect(rxStarts()).toBe(1);
    expect([...visibleToasts]).toEqual([]);

    runtime.setRxLive(true);
    await openPending();
    expect(rxStarts()).toBe(2);
    refuse(audio(), 'radio_not_connected');
    expect(runtime.rxEnabled).toBe(false);
    expect([...visibleToasts]).toEqual([RADIO_NOT_CONNECTED_TOAST]);
  });

  it('shows an automatic refusal when LIVE has no further restart pending', async () => {
    await watchToasts();
    const runtime = await listening();
    await attemptStarts();
    expect(rxStarts()).toBe(1);
    expect([...visibleToasts]).toEqual([]);

    await radioReturns();
    expect(runtime.rxEnabled).toBe(true);
    refuse(audio(), 'radio_not_connected');
    await radioReturns(3);
    expect(runtime.rxEnabled).toBe(false);
    expect([...visibleToasts]).toEqual([RADIO_NOT_CONNECTED_TOAST]);
  });

  it('clears a refused LIVE press on the first RX frame of a later automatic start', async () => {
    await watchToasts();
    await listening();
    const { emitLocalNotification } = await import('$lib/transport/ws-client');
    sendState(control(), false);
    await settle();

    const refused = audio();
    refuse(refused, 'radio_not_connected');
    expect([...visibleToasts]).toEqual([RADIO_NOT_CONNECTED_TOAST]);
    sendAudioFormat(refused);
    emitLocalNotification('error', 'Station playback device missing', 'txAudioStationDeviceMissing');
    await radioReturns();

    sendAudioFormat(audio());
    sendRxAudio(refused);
    expect([...visibleToasts]).toEqual([RADIO_NOT_CONNECTED_TOAST, 'txAudioStationDeviceMissing']);
    sendRxAudio(audio());
    expect([...visibleToasts]).toEqual(['txAudioStationDeviceMissing']);
  });

  it('asks again when the station closes the socket at the attempt (Core 3.6.9)', async () => {
    const runtime = await listening();
    station.generation += 1;
    control().simulateClose(1008, 'controller revoked');
    // The page waits its reconnect backoff; the port opens meanwhile.
    await vi.advanceTimersByTimeAsync(3_000);
    await openPending();
    await openPending();

    expect(rxStarts()).toBe(2);
    expect(runtime.rxEnabled).toBe(true);
  });

  it('a LIVE press after a refusal asks again', async () => {
    const runtime = await listening();
    const { makeRxAudioHandlers } = await import('../commands/panel-commands');
    refuse(audio(), 'format');
    await settle();
    const asked = rxStarts();

    makeRxAudioHandlers().onMonitorModeChange('live');
    await settle();
    await openPending();

    expect(rxStarts()).toBe(asked + 1);
    expect(runtime.rxEnabled).toBe(true);
  });

  it('does not re-ask on its own after a refusal while the radio is there', async () => {
    const runtime = await listening();
    refuse(audio(), 'format');
    await settle();
    const asked = rxStarts();

    await radioReturns(5);

    expect(rxStarts()).toBe(asked);
    expect(runtime.rxEnabled).toBe(false);
  });

  it('asks nothing when the user left LIVE while the radio was away', async () => {
    const runtime = await listening();
    const { makeRxAudioHandlers } = await import('../commands/panel-commands');
    await attemptStarts();
    refuse(audio());
    await settle();
    makeRxAudioHandlers().onMonitorModeChange('radio');
    await settle();
    const asked = rxStarts();

    await radioReturns(3);

    expect(rxStarts()).toBe(asked);
    expect(runtime.rxEnabled).toBe(false);
  });

  it('sends nothing for transmit across the outage and the return (MOR-6111)', async () => {
    await listening();
    await attemptStarts();
    refuse(audio());
    await settle();

    await radioReturns(3);

    expect(transmitFrames()).toEqual([]);
  });

  it('two LIVE presses while sound runs send one start', async () => {
    await listening();
    const { makeRxAudioHandlers } = await import('../commands/panel-commands');

    makeRxAudioHandlers().onMonitorModeChange('live');
    makeRxAudioHandlers().onMonitorModeChange('live');
    await settle();
    await openPending();

    expect(rxStarts()).toBe(1);
  });

  it('asks once per return, not once per state message', async () => {
    await listening();
    await attemptStarts();
    refuse(audio());
    await settle();
    const asked = rxStarts();
    await radioReturns(5);
    expect(rxStarts()).toBe(asked + 1);
    refuse(audio());
    await settle();
    await radioReturns(5);
    expect(rxStarts()).toBe(asked + 1);

    for (let i = 0; i < 5; i += 1) sendState(control(), false);
    await settle();
    await radioReturns(5);

    expect(rxStarts()).toBe(asked + 2);
  });

  it('RADIO then LIVE gets the sound back after a refusal', async () => {
    const runtime = await listening();
    const { makeRxAudioHandlers } = await import('../commands/panel-commands');
    refuse(audio(), 'format');
    await settle();
    const asked = rxStarts();

    makeRxAudioHandlers().onMonitorModeChange('radio');
    await settle();
    makeRxAudioHandlers().onMonitorModeChange('live');
    await settle();
    await openPending();

    expect(rxStarts()).toBe(asked + 1);
    expect(runtime.rxEnabled).toBe(true);
  });

  it('keeps the player context while LIVE is wanted over an audio capability loss, and closes it on LIVE off (MOR-7168)', async () => {
    const runtime = await listening();
    const { audioManager } = await import('$lib/audio/audio-manager');
    const caps = await import('$lib/stores/capabilities.svelte');
    const player = (audioManager as unknown as {
      rxPlayer: { start: ReturnType<typeof vi.fn>; stop: ReturnType<typeof vi.fn> };
    }).rxPlayer;
    player.start.mockClear();
    player.stop.mockClear();

    // The station stops offering audio while LIVE is still wanted: the
    // resource stops automatically with the context kept, not closed.
    caps.setCapabilities({ ...caps.getCapabilities()!, audio: false, capabilities: [] });
    await settle();
    expect(runtime.rxEnabled).toBe(false);
    expect(player.stop).toHaveBeenCalledTimes(1);
    expect(player.stop).toHaveBeenLastCalledWith({ keepContext: true });

    // LIVE off while the link is away: no driver stop follows the release,
    // so the kept context is closed here and none stays open.
    runtime.setRxLive(false);
    await settle();
    expect(player.stop).toHaveBeenCalledTimes(2);
    expect(player.stop).toHaveBeenLastCalledWith();
  });
});

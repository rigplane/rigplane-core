/**
 * MOR-6056 / MOR-6695 / MOR-6717: LIVE receive audio across radio outages.
 *
 * Real FrontendRuntime, resource demand, control WsChannel, stores and
 * AudioManager. Faked: the two sockets, the capabilities request, the
 * controller client and the audio player/microphone.
 *
 * The station starts a new provider generation at the START of each reopen
 * attempt, before the port is open (YaesuCatPoller._try_reconnect).
 * The page should resume LIVE when the radio returns.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MockWebSocket, instances } from '../../transport/__tests__/support/fake-ws-backend';
import { AUDIO_HEADER_SIZE, CODEC_PCM16, FRAME_DURATION_MS, MSG_TYPE_RX, SAMPLE_RATE } from '../../audio/constants';

const station = vi.hoisted(() => ({ generation: 0 }));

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

function sendState(socket: MockWebSocket, radioReady: boolean, rigConnected = radioReady): void {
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
        connection: { rigConnected, radioReady, controlConnected: true },
      },
    },
  }));
}

const settle = () => vi.advanceTimersByTimeAsync(20);
const controls = () => instances.filter((socket) => socket.url.includes('/api/v1/ws'));
const control = () => controls()[controls().length - 1]!;
const audios = () => instances.filter((socket) => socket.url.includes('/api/v1/audio'));
const audio = () => audios()[audios().length - 1]!;
const countRxFrames = (type: 'audio_start' | 'audio_stop') => audios().flatMap((socket) => socket.sent)
  .filter((raw) => raw.includes(`"type":"${type}"`) && raw.includes('"direction":"rx"')).length;
const rxStarts = () => countRxFrames('audio_start');
const rxStops = () => countRxFrames('audio_stop');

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
    const { onMessage } = await import('$lib/transport/ws-client');
    stopWatchingToasts = onMessage((message) => {
      if (message.type === 'notification' && message.code) visibleToasts.add(message.code);
    }, (codes) => {
      for (const code of codes) visibleToasts.delete(code);
    });
    cleanup = await runtime.bootstrap();
    await openPending();
    runtime.setRxLive(true);
    await settle();
    await openPending();
    expect(rxStarts()).toBe(1);
    expect(runtime.rxEnabled).toBe(true);
    return runtime;
  }

  /** Each reopen attempt advances the generation. Its first state may already be ready. */
  async function attemptStarts(radioReady = false, rigConnected = radioReady): Promise<void> {
    station.generation += 1;
    sendState(control(), radioReady, rigConnected);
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

  it('stops once through repeated reopen attempts and starts once when the radio is ready', async () => {
    const runtime = await listening();
    expect(rxStops()).toBe(0);

    for (let attempt = 0; attempt < 15; attempt += 1) {
      await attemptStarts();
      expect(rxStarts()).toBe(1);
      expect(rxStops()).toBe(1);
      expect(runtime.rxEnabled).toBe(false);
    }

    await radioReturns(3);

    expect(rxStarts()).toBe(2);
    expect(rxStops()).toBe(1);
    expect(runtime.rxEnabled).toBe(true);
  });

  it('restarts once when the first state of a new generation is already ready', async () => {
    const runtime = await listening();

    await attemptStarts(true);
    await radioReturns(3);

    expect(rxStarts()).toBe(2);
    expect(rxStops()).toBe(1);
    expect(runtime.rxEnabled).toBe(true);
  });

  it('can restart on a connected backend whose command stream is degraded', async () => {
    const runtime = await listening();

    await attemptStarts(false, true);

    expect(rxStarts()).toBe(2);
    expect(rxStops()).toBe(1);
    expect(runtime.rxEnabled).toBe(true);

    refuse(audio());
    sendState(control(), false, true);
    await openPending();
    expect(rxStarts()).toBe(2);

    await radioReturns();
    expect(rxStarts()).toBe(3);
    expect(runtime.rxEnabled).toBe(true);
  });

  it('asks again when the refusal arrives after the radio is already back', async () => {
    const runtime = await listening();
    await attemptStarts();
    runtime.setRxLive(true);
    await openPending();
    const asked = rxStarts();
    expect(asked).toBe(2);
    await radioReturns();
    expect(rxStarts()).toBe(asked);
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

  it('keeps two automatic USB refusals quiet across provider generations until RX arrives', async () => {
    const runtime = await listening();
    const { getAudioState } = await import('$lib/stores/audio.svelte');
    sendRxAudio(audio());

    for (const starts of [2, 3]) {
      await attemptStarts();
      expect(rxStarts()).toBe(starts - 1);
      expect([...visibleToasts]).toEqual([]);

      // The port opens before the command stream is ready. LIVE gets one try.
      sendState(control(), false, true);
      await settle();
      await openPending();
      expect(rxStarts()).toBe(starts);

      const socket = audio();
      refuse(socket, 'radio_not_connected');
      expect(getAudioState().rxError).toBe(true);
      expect([...visibleToasts]).toEqual([]);
      sendAudioFormat(socket);
      await settle();
      expect(rxStarts()).toBe(starts);
      expect(runtime.rxEnabled).toBe(false);
      expect([...visibleToasts]).toEqual([]);
    }

    await radioReturns();
    expect(rxStarts()).toBe(4);
    sendAudioFormat(audio());
    expect([...visibleToasts]).toEqual([]);
    sendRxAudio(audio());
    expect(runtime.rxEnabled).toBe(true);
    expect([...visibleToasts]).toEqual([]);
  });

  it('keeps two automatic network refusals quiet before and after ready state', async () => {
    const runtime = await listening();
    const { getAudioState } = await import('$lib/stores/audio.svelte');
    sendRxAudio(audio());
    sendState(control(), false);
    await settle();
    audio().simulateClose(1006, '');
    await vi.advanceTimersByTimeAsync(3_000);
    await openPending();
    expect(rxStarts()).toBe(2);

    refuse(audio(), 'radio_not_connected');
    expect(getAudioState().rxError).toBe(true);
    expect([...visibleToasts]).toEqual([]);
    await settle();
    expect(rxStops()).toBe(1);
    expect(rxStarts()).toBe(2);
    expect([...visibleToasts]).toEqual([]);

    sendState(control(), false, true);
    await settle();
    await openPending();
    expect(rxStarts()).toBe(3);
    sendState(control(), true);
    await settle();
    expect(rxStarts()).toBe(3);
    expect([...visibleToasts]).toEqual([]);

    refuse(audio(), 'radio_not_connected');
    expect(getAudioState().rxError).toBe(true);
    expect([...visibleToasts]).toEqual([]);
    await settle();
    await openPending();
    expect(rxStops()).toBe(2);
    expect(rxStarts()).toBe(4);
    expect([...visibleToasts]).toEqual([]);
    sendAudioFormat(audio());
    expect([...visibleToasts]).toEqual([]);
    sendRxAudio(audio());
    expect(runtime.rxEnabled).toBe(true);
    expect([...visibleToasts]).toEqual([]);
  });

  it('shows an automatic refusal when LIVE has no further restart pending', async () => {
    const runtime = await listening();
    await attemptStarts();
    await radioReturns();
    expect(rxStarts()).toBe(2);

    const socket = audio();
    refuse(socket, 'radio_not_connected');
    expect([...visibleToasts]).toEqual([RADIO_NOT_CONNECTED_TOAST]);
    sendAudioFormat(socket);
    await radioReturns(3);
    expect(rxStarts()).toBe(2);
    expect(runtime.rxEnabled).toBe(false);
    expect([...visibleToasts]).toEqual([RADIO_NOT_CONNECTED_TOAST]);
  });

  it('clears a refused LIVE press on the first RX frame of a later automatic start', async () => {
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
    expect(rxStarts()).toBe(2);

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

  it('a LIVE press while the radio is away sends the request and surfaces a refusal', async () => {
    const runtime = await listening();
    const { makeRxAudioHandlers } = await import('../commands/panel-commands');
    const { getAudioState } = await import('$lib/stores/audio.svelte');
    await attemptStarts();

    makeRxAudioHandlers().onMonitorModeChange('live');
    await openPending();
    expect(rxStarts()).toBe(2);
    refuse(audio(), 'radio_not_connected');
    expect([...visibleToasts]).toEqual([RADIO_NOT_CONNECTED_TOAST]);
    await settle();

    expect(getAudioState().rxError).toBe(true);
    expect(runtime.rxEnabled).toBe(false);
    expect(rxStarts()).toBe(2);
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

  it.each(['radio', 'mute'])('does not restart after switching from LIVE to %s during an outage', async (mode) => {
    const runtime = await listening();
    const { makeRxAudioHandlers } = await import('../commands/panel-commands');
    await attemptStarts();
    makeRxAudioHandlers().onMonitorModeChange(mode);
    await settle();
    const asked = rxStarts();

    await radioReturns(3);

    expect(rxStarts()).toBe(asked);
    expect(runtime.rxEnabled).toBe(false);
  });

  it('does not restart when ready state arrives during disconnect', async () => {
    const runtime = await listening();
    const { systemController } = await import('../system-controller');
    await attemptStarts();

    let unblock!: () => void;
    const barrier = new Promise<void>((resolve) => { unblock = resolve; });
    const unregister = systemController.registerPreDisconnectBarrier(() => barrier);
    const disconnect = systemController.disconnect();
    try {
      await radioReturns();
      expect(rxStarts()).toBe(1);
      expect(runtime.rxEnabled).toBe(false);
    } finally {
      unregister();
      unblock();
      await disconnect;
    }
  });

  it('sends nothing for transmit across the outage and the return (MOR-6111)', async () => {
    await listening();
    await attemptStarts();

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
});

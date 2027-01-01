/**
 * MOR-7168: a remote page keeps its receive AudioContext over a lost
 * controller grant while LIVE is still wanted.
 *
 * Real FrontendRuntime + SystemController + AudioManager + RxPlayer (the
 * context is a stubbed AudioContext counting constructions and closes).
 * Faked: the two sockets, the capabilities request, the controller client
 * (remote, with captured loss handlers) and the microphone.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MockWebSocket, instances } from '../../transport/__tests__/support/fake-ws-backend';
import { SAMPLE_RATE } from '../../audio/constants';
import type { ControllerClient } from '$lib/transport/controller-client';

type ControllerBoundary = Pick<ControllerClient,
  'remote' | 'active' | 'epoch' | 'session' | 'role' | 'prepare' | 'waitForPrimary'
  | 'release' | 'lose' | 'onLoss' | 'onReauth' | 'onRefusal' | 'onChange' | 'current' | 'valid'
  | 'protocols' | 'headers' | 'assertHostAction' | 'recover' | 'reset' | 'attached'
  | 'controlOpened' | 'acknowledge' | 'setLateSessionGate' | 'sessionMode' | 'pttStyle'>;

const station = vi.hoisted(() => ({ generation: 0 }));

const audio = vi.hoisted(() => ({ constructions: 0, closes: 0 }));

const controller = vi.hoisted(() => {
  const lossHandlers = new Set<() => void>();
  return {
    remote: true,
    active: true,
    epoch: 7,
    session: true,
    sessionMode: true,
    pttStyle: 'momentary',
    role: 'primary',
    prepare: vi.fn(async () => {}),
    waitForPrimary: vi.fn(async () => {}),
    release: vi.fn(async () => {}),
    lose: vi.fn(),
    onLoss: vi.fn((callback: () => void) => {
      lossHandlers.add(callback);
      return () => { lossHandlers.delete(callback); };
    }),
    onReauth: vi.fn<ControllerClient['onReauth']>(() => () => {}),
    onRefusal: vi.fn<ControllerClient['onRefusal']>(() => () => {}),
    onChange: vi.fn((_callback: () => void) => () => {}),
    current: vi.fn(() => true),
    valid: vi.fn(() => true),
    protocols: vi.fn(() => [] as string[]),
    headers: vi.fn(() => ({})),
    reset: vi.fn<ControllerClient['reset']>(),
    controlOpened: vi.fn<ControllerClient['controlOpened']>(),
    acknowledge: vi.fn(() => false),
    setLateSessionGate: vi.fn<ControllerClient['setLateSessionGate']>(() => () => {}),
    assertHostAction: vi.fn(),
    // The remote tests never take a session: no recovery runs.
    recover: vi.fn<ControllerClient['recover']>().mockResolvedValue(false),
    attached: vi.fn<ControllerClient['attached']>(),
    lossHandlers,
  } satisfies ControllerBoundary & { lossHandlers: Set<() => void> };
});

vi.mock('$lib/transport/controller-client', async (original) => ({
  ...await original<typeof import('$lib/transport/controller-client')>(),
  controllerClient: controller,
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
const audios = () => instances.filter((socket) => socket.url.includes('/api/v1/audio'));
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

describe('remote page keeps its receive context over a lost controller grant (MOR-7168)', () => {
  let originalWebSocket: typeof WebSocket;
  let originalAudioContext: typeof AudioContext;
  let cleanup: (() => Promise<void>) | null = null;

  beforeEach(() => {
    instances.length = 0;
    revision = 0;
    station.generation = 0;
    audio.constructions = 0;
    audio.closes = 0;
    controller.lossHandlers.clear();
    controller.prepare.mockClear();
    controller.release.mockClear();
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the fake socket as the global WebSocket
    globalThis.WebSocket = MockWebSocket;
    originalAudioContext = globalThis.AudioContext;
    const ctx = {
      state: 'running', sampleRate: SAMPLE_RATE, currentTime: 0, destination: {},
      resume: vi.fn().mockResolvedValue(undefined),
      suspend: vi.fn().mockImplementation(() => {
        ctx.state = 'suspended';
        return Promise.resolve();
      }),
      close: vi.fn().mockImplementation(() => {
        audio.closes += 1;
        ctx.state = 'closed';
        return Promise.resolve();
      }),
      createGain: vi.fn(() => ({ gain: { value: 1 }, connect: vi.fn() })),
      createStereoPanner: vi.fn(() => ({ pan: { value: 0 }, connect: vi.fn() })),
      createChannelSplitter: vi.fn(() => ({ connect: vi.fn() })),
      createWaveShaper: vi.fn(() => ({ curve: null, connect: vi.fn() })),
      createBuffer: vi.fn((ch: number, n: number, sr: number) => {
        const planes = Array.from({ length: ch }, () => new Float32Array(n));
        return { duration: n / sr, length: n, numberOfChannels: ch,
          getChannelData: (channel: number) => planes[channel] };
      }),
      createBufferSource: vi.fn(() => ({
        buffer: null, connect: vi.fn(), start: vi.fn(), stop: vi.fn(),
        addEventListener: vi.fn(), removeEventListener: vi.fn(),
      })),
    };
    // @ts-expect-error the fake counts constructions; every one is shared
    globalThis.AudioContext = vi.fn(() => {
      audio.constructions += 1;
      return ctx;
    });
    // MOR-6872: a LIVE choice through the handlers is remembered per radio;
    // each case starts without one.
    localStorage.clear();
    vi.useFakeTimers();
    vi.resetModules();
  });

  afterEach(async () => {
    await cleanup?.();
    cleanup = null;
    const { audioManager } = await import('$lib/audio/audio-manager');
    audioManager.destroy();
    vi.useRealTimers();
    globalThis.WebSocket = originalWebSocket;
    globalThis.AudioContext = originalAudioContext;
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
    expect(audio.constructions).toBe(1);
    return runtime;
  }

  function fireLoss(): void {
    // Every channel and the runtime hear of it, as from the real client.
    for (const callback of [...controller.lossHandlers]) callback();
  }

  async function reconnect(): Promise<void> {
    const { runtime } = await import('../frontend-runtime');
    await runtime.system.connect();
    await settle();
    // The first pass opens the control socket and delivers the ready state
    // (which restarts receive and creates the audio socket); the second
    // pass opens that audio socket so the start is sent.
    await openPending();
    await openPending();
  }

  function playerOf(manager: { rxPlayer: unknown }): { kept: boolean; ctx: unknown } {
    return manager.rxPlayer as { kept: boolean; ctx: unknown };
  }

  it('loses the controller while LIVE is wanted, reconnects, and receives on the same context', async () => {
    const runtime = await listening();
    const { audioManager } = await import('$lib/audio/audio-manager');
    const parked = playerOf(audioManager as unknown as { rxPlayer: unknown }).ctx;

    // The grant is lost: the automatic disconnect parks the context.
    fireLoss();
    await settle();
    expect(runtime.rxEnabled).toBe(false);
    expect(audio.constructions).toBe(1);
    expect(audio.closes).toBe(0);
    expect(playerOf(audioManager as unknown as { rxPlayer: unknown }).kept).toBe(true);

    // The operator reconnects: receive restarts on that same context.
    await reconnect();
    expect(rxStarts()).toBe(2);
    expect(runtime.rxEnabled).toBe(true);
    expect(audio.constructions).toBe(1);
    expect(audio.closes).toBe(0);
    expect(playerOf(audioManager as unknown as { rxPlayer: unknown }).ctx).toBe(parked);
    expect(playerOf(audioManager as unknown as { rxPlayer: unknown }).kept).toBe(false);
  });

  it('closes the kept context on LIVE off while the grant is lost', async () => {
    const runtime = await listening();
    const { audioManager } = await import('$lib/audio/audio-manager');

    fireLoss();
    await settle();
    expect(audio.closes).toBe(0);

    // LIVE off while the link is away: no driver stop follows the release,
    // so the kept context is closed here.
    runtime.setRxLive(false);
    await settle();
    expect(runtime.rxEnabled).toBe(false);
    expect(audio.constructions).toBe(1);
    expect(audio.closes).toBe(1);
    expect(playerOf(audioManager as unknown as { rxPlayer: unknown }).kept).toBe(false);
  });

  it('closes the kept context on runtime cleanup after the loss', async () => {
    await listening();

    fireLoss();
    await settle();
    expect(audio.closes).toBe(0);

    // The runtime cleanup starts an automatic disconnect first (which keeps),
    // and still ends with every context closed — including the second
    // destroyAudio the system teardown runs.
    await cleanup!();
    cleanup = null;
    expect(audio.constructions).toBe(1);
    expect(audio.closes).toBe(1);
  });

  it('closes the reconnected context on an explicit disconnect', async () => {
    const runtime = await listening();
    const { audioManager } = await import('$lib/audio/audio-manager');

    fireLoss();
    await settle();
    await reconnect();
    expect(audio.constructions).toBe(1);
    expect(audio.closes).toBe(0);

    // An explicit disconnect is the operator's own stop: it closes.
    await runtime.system.disconnect();
    expect(runtime.rxEnabled).toBe(false);
    expect(audio.constructions).toBe(1);
    expect(audio.closes).toBe(1);
  });

  it('a failed bootstrap keeps a parked context and rejects with the admission failure', async () => {
    const { runtime } = await import('../frontend-runtime');
    const { audioManager } = await import('$lib/audio/audio-manager');
    // A context parked before the mount attempt (LIVE still wanted).
    audioManager.startRx();
    audioManager.stopRx({ automatic: true, keepContext: true });
    expect(audio.constructions).toBe(1);
    expect(playerOf(audioManager as unknown as { rxPlayer: unknown }).kept).toBe(true);

    controller.prepare.mockRejectedValueOnce(new Error('controller busy'));
    await expect(runtime.bootstrap()).rejects.toThrow('controller busy');
    // The catch-path rollback is automatic, not an acknowledgement: the
    // parked context stays, and nothing else was built.
    expect(playerOf(audioManager as unknown as { rxPlayer: unknown }).kept).toBe(true);
    expect(audio.constructions).toBe(1);
    expect(audio.closes).toBe(0);
  });
});

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ManagedTxController } from '../../runtime/tx-controller/managed-controller';
import type { ControllerRole } from '../../transport/message-transport';
import type { RxAudioFocus, RxPlaybackDiagnostics, RxPlayer } from '../rx-player';
import type { TxCaptureFailure, TxCaptureFailureCode } from '../tx-mic';
import { validateCapabilities } from '$lib/types/capabilities';
import stateWireGoldens from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';

const txFailure = (code: TxCaptureFailureCode, category: string, reason: string): TxCaptureFailure => ({
  code, category, reason, at: Date.now(),
});

const rxStart = vi.fn();
const rxStop = vi.fn();
const rxFlush = vi.fn();
const rxSetJitterBounds = vi.fn();
const rxConstruct = vi.fn();
const rxDiagnosticSnapshot = vi.fn((): ReturnType<RxPlayer['diagnosticSnapshot']> => ({
  preRouting: { channelCount: 1, frameCount: 480, channels: [{ rms: 0.1, peak: 0.2 }] } as {
    channelCount: number; frameCount: number; channels: { rms: number; peak: number }[];
  } | null,
  decodedStatus: 'fresh', decodedAgeMs: 0,
  volume: 1, focus: 'both', splitStereo: false, preGain: 1, mainGain: 1, subGain: 1,
  sinkSelection: 'unsupported',
  ...{ underruns: 3, bufferDepthMs: 140, droppedFrames: 2 },
  playback: { schemaVersion: 1, contextState: 'running', sampleRate: 48000, receivedFrames: 2,
    validFrames: 2, decodedFrames: 2, pcmPeak: 20, scheduledFrames: 2, suspendedDrops: 0,
    resumeOutcome: 'resolved', lastResumeError: null },
}));
const playback: RxPlaybackDiagnostics = {
  schemaVersion: 1, contextState: 'suspended', sampleRate: 48000,
  receivedFrames: 2, validFrames: 2, decodedFrames: 0, pcmPeak: null,
  scheduledFrames: 0, suspendedDrops: 2, resumeOutcome: 'rejected', lastResumeError: 'NotAllowedError',
};
const rxStats = vi.fn((): ReturnType<RxPlayer['stats']> => ({ underruns: 3, bufferDepthMs: 140, droppedFrames: 2, playback }));
const rxOutputSink = vi.fn((): ReturnType<RxPlayer['outputSink']> => ({
  selection: 'unsupported', sinkClass: 'unknown',
}));
const txStart = vi.fn().mockResolvedValue(null);
const txStop = vi.fn();
const txApplyServerCodec = vi.fn(() => ({ switched: false, error: null }));
let txCaptureFailureCategory: string | null = null;
let txCaptureEpoch = 0;
let txCaptureDied: ((failure: TxCaptureFailure) => void) | null = null;
let txSend: ((data: ArrayBuffer) => void) | null = null;

// The members AudioManager consumes, taken from the producer's own class so a
// changed RxPlayer member fails type checking here (review round 1).
type ConsumedRxPlayer = Pick<RxPlayer,
  'start' | 'stop' | 'flush' | 'setJitterBounds' | 'stats' | 'diagnosticSnapshot' | 'outputSink'
  | 'setFocus' | 'setSplitStereo' | 'setChannelGainDb'
  | 'focus' | 'splitStereo' | 'mainGainDb' | 'subGainDb' | 'volume'>;

vi.mock('../rx-player', () => ({
  RxPlayer: class implements ConsumedRxPlayer {
    constructor(enabled: boolean) { rxConstruct(enabled); }
    start = rxStart;
    stop = rxStop;
    flush = rxFlush;
    setJitterBounds = rxSetJitterBounds;
    stats = rxStats;
    diagnosticSnapshot = rxDiagnosticSnapshot;
    outputSink = rxOutputSink;
    setFocus = vi.fn();
    setSplitStereo = vi.fn();
    setChannelGainDb = vi.fn();
    get focus(): RxAudioFocus { return 'main'; }
    get splitStereo() { return true; }
    get mainGainDb() { return 0; }
    get subGainDb() { return 0; }
    get volume() { return 1; }
    set volume(_value: number) {}
  },
}));

vi.mock('../tx-mic', () => ({
  TxMic: class {
    start = txStart;
    stop = txStop;
    applyServerCodec = txApplyServerCodec;
    get active() { return true; }
    get lastCaptureFailureCategory() { return txCaptureFailureCategory; }
    get captureEpoch() { return txCaptureEpoch; }
    static supported() { return true; }
    constructor(
      send: (data: ArrayBuffer) => void,
      onCaptureDied?: (failure: TxCaptureFailure) => void,
    ) {
      txCaptureDied = onCaptureDied ?? null;
      txSend = send;
    }
  },
}));

vi.mock('../../stores/connection.svelte', () => ({
  setAudioConnected: vi.fn(),
}));

vi.mock('../../stores/audio.svelte', () => ({
  setRxEnabled: vi.fn(),
  setTxEnabled: vi.fn(),
  setTxCodecFallback: vi.fn(),
  setRxError: vi.fn(),
  setTxError: vi.fn(),
}));

class FakeWebSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  static instances: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  binaryType = '';
  sent: unknown[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  onclose: ((event: { code: number; reason: string }) => void) | null = null;

  protocol: string;
  constructor(public url: string, public protocols: string[] = []) {
    this.protocol = protocols[0] ?? '';
    FakeWebSocket.instances.push(this);
  }

  send(data: unknown) {
    this.sent.push(data);
  }

  close() {
    this.readyState = 3;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  /** Simulate the server dropping this socket (soft_reconnect / audio
   *  re-arm): fires onclose so the manager's reconnect path runs. */
  serverClose(code = 1006, reason = 'rearm') {
    this.readyState = 3;
    this.onclose?.({ code, reason });
  }
}

describe('candidate-only RX numeric overlay', () => {
  beforeEach(() => {
    vi.resetModules(); vi.clearAllMocks(); vi.useFakeTimers();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
  });
  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.unstubAllEnvs(); vi.unstubAllGlobals(); vi.useRealTimers();
  });

  it('subscribes to capabilities only on first active use', async () => {
    const capabilities = await import('$lib/stores/capabilities.svelte');
    const subscribe = vi.spyOn(capabilities, 'subscribeCapabilities');
    const { audioManager } = await import('../audio-manager');
    expect(subscribe).not.toHaveBeenCalled();
    audioManager.setAudioConfig({ main_gain_db: 0 });
    audioManager.setAudioConfig({ main_gain_db: 0 });
    expect(subscribe).toHaveBeenCalledOnce();
    audioManager.destroy();
    subscribe.mockRestore();
  });

  it.each([undefined, '0'])('does not observe or display in an ordinary build (%s)', async (flag) => {
    vi.stubEnv('VITE_RX_AUDIO_DIAGNOSTIC', flag);
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost', search: '?rxAudioDiagnostic=1' });
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx(); vi.advanceTimersByTime(2000);
    expect(rxConstruct).toHaveBeenCalledWith(false);
    expect(rxDiagnosticSnapshot).not.toHaveBeenCalled();
    expect(document.querySelector('[data-rx-audio-diagnostic]')).toBeNull();
  });

  it('shows bounded read-only local observations and tears them down without changing uplink', async () => {
    vi.stubEnv('VITE_RX_AUDIO_DIAGNOSTIC', '1');
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost' });
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const overlay = document.querySelector<HTMLElement>('[data-rx-audio-diagnostic]')!;
    expect(rxConstruct).toHaveBeenCalledWith(true);
    expect(overlay.textContent).toContain('Pre-routing');
    expect(overlay.textContent).toContain('Scheduled');
    expect(overlay.textContent).toContain('Physical output: unverified');
    expect(overlay.style.position).toBe('fixed');
    expect(overlay.style.pointerEvents).toBe('none');
    expect(overlay.querySelector('button, input, select, a, [tabindex]')).toBeNull();
    expect(overlay.hasAttribute('tabindex')).toBe(false);
    expect(overlay.getAttribute('aria-hidden')).toBe('true');
    expect(rxDiagnosticSnapshot).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(999);
    expect(rxDiagnosticSnapshot).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1);
    expect(rxDiagnosticSnapshot).toHaveBeenCalledTimes(2);
    rxDiagnosticSnapshot.mockReturnValueOnce({
      ...rxDiagnosticSnapshot()!, preRouting: null, decodedStatus: 'expired', decodedAgeMs: 2001,
    });
    vi.advanceTimersByTime(1000);
    expect(overlay.textContent).toContain('expired');
    expect(overlay.textContent).not.toContain('RMS=');
    const ws = FakeWebSocket.instances[0]; ws.open(); ws.sent = [];
    vi.advanceTimersByTime(1500);
    expect(ws.sent.map(s => JSON.parse(s as string)).filter(m => m.type === 'audio_stats')).toEqual([{
      type: 'audio_stats', underruns: 3, buffer_depth_ms: 140, dropped_frames: 2,
      playback, microphoneCaptureError: null, rxSilentWhileFed: false,
      rxSession: {
        schemaVersion: 1,
        attach: {
          contextState: playback.contextState, sampleRate: playback.sampleRate,
          sinkSelection: 'unsupported', sinkClass: 'unknown',
        },
        recentStops: [],
        stopCount: 0,
      },
    }]);
    audioManager.stopRx();
    expect(document.querySelector('[data-rx-audio-diagnostic]')).toBeNull();
    const calls = rxDiagnosticSnapshot.mock.calls.length;
    vi.advanceTimersByTime(3000);
    expect(rxDiagnosticSnapshot).toHaveBeenCalledTimes(calls);
  });

  it('isolates observation failure from RX and removes its timer and overlay', async () => {
    vi.stubEnv('VITE_RX_AUDIO_DIAGNOSTIC', '1');
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost' });
    rxDiagnosticSnapshot.mockImplementationOnce(() => { throw new Error('observation unavailable'); });
    const { audioManager } = await import('../audio-manager');
    expect(() => audioManager.startRx()).not.toThrow();
    expect(audioManager.rxEnabled).toBe(true);
    expect(document.querySelector('[data-rx-audio-diagnostic]')).toBeNull();
    expect(txStart).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe('AudioManager controller currency', () => {
  beforeEach(() => {
    vi.resetModules(); vi.useFakeTimers(); vi.clearAllMocks();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
  });
  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy(); vi.useRealTimers(); vi.unstubAllGlobals();
  });

  function binding(current: () => boolean) {
    return {
      remote: () => true, ready: current, epoch: () => 7,
      current: (epoch: number) => epoch === 7 && current(),
      protocols: () => [`rigplane-controller-v1.${'a'.repeat(64)}`],
      role: (): ControllerRole => 'primary',
    };
  }

  it('attaches RX/audio to the lease and never re-arms TX after audio loss', async () => {
    const { audioManager } = await import('../audio-manager');
    let current = true;
    audioManager.setControllerBinding(binding(() => current));
    audioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    expect(socket.protocols).toEqual([`rigplane-controller-v1.${'a'.repeat(64)}`]);
    expect(socket.url).not.toContain('a'.repeat(64));
    socket.open();
    const starting = audioManager.startTx();
    await vi.advanceTimersByTimeAsync(0);
    socket.onmessage?.({ data: JSON.stringify({ type: 'audio_tx_format', codec: 'opus' }) });
    await starting;
    current = false;
    txSend?.(new ArrayBuffer(4));
    expect(socket.sent.some((frame) => frame instanceof ArrayBuffer)).toBe(false);
    socket.serverClose();
    expect(audioManager.txEnabled).toBe(false);
    expect(txStop).toHaveBeenCalled();
    current = true;
    await vi.advanceTimersByTimeAsync(500);
    const reconnected = FakeWebSocket.instances[1];
    reconnected.open();
    expect(reconnected.sent.some((raw) => {
      const msg = JSON.parse(raw as string); return msg.type === 'audio_start' && msg.direction === 'tx';
    })).toBe(false);
  });

  it('rejects a late microphone start after authority loss without enabling TX', async () => {
    const { audioManager } = await import('../audio-manager');
    let current = true;
    audioManager.setControllerBinding(binding(() => current));
    let settle!: () => void;
    txStart.mockImplementationOnce(() => new Promise((resolve) => { settle = () => resolve(null); }));
    const pending = audioManager.startTx();
    current = false;
    audioManager.stopTx();
    settle();
    expect(await pending).not.toBeNull();
    expect(audioManager.txEnabled).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it('does not request capture or open audio without current control', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setControllerBinding(binding(() => false));
    expect(await audioManager.startTx()).not.toBeNull();
    expect(txStart).not.toHaveBeenCalled();
    expect(FakeWebSocket.instances).toHaveLength(0);
  });
});

describe('AudioManager TX start failure latch (MOR-3753)', () => {
  beforeEach(() => {
    vi.resetModules(); vi.useFakeTimers(); vi.clearAllMocks();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
  });
  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy(); vi.useRealTimers(); vi.unstubAllGlobals();
  });

  /** The store mock is re-created by each resetModules import; read the
   *  instance the freshly imported manager is wired to. */
  async function rig() {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');
    return { audioManager, setTxError: vi.mocked(audio.setTxError) };
  }

  it.each<[TxCaptureFailureCode, string]>([
    ['permission', 'NotAllowedError'],
    ['unsupported', 'capture-unsupported'],
    ['insecure-context', 'insecure-context'],
    ['capture', 'NotFoundError'],
    ['capture', 'unknown'],
  ])('genuine capture failure %s/%s latches the failed state without TX admission', async (code, category) => {
    const failure = txFailure(code, category, `${category} cause`);
    txStart.mockResolvedValueOnce(failure);
    const { audioManager, setTxError } = await rig();
    audioManager.setOperatorNotifier(vi.fn());

    await expect(audioManager.startTx()).resolves.toBe(failure.reason);

    expect(audioManager.txEnabled).toBe(false);
    expect(setTxError).toHaveBeenLastCalledWith(true);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it('a retry clears the latch at entry while the new capture is pending; a fresh genuine failure re-latches', async () => {
    const first = txFailure('permission', 'NotAllowedError', 'permission denied');
    txStart.mockResolvedValueOnce(first);
    const { audioManager, setTxError } = await rig();
    await expect(audioManager.startTx()).resolves.toBe(first.reason);
    expect(setTxError).toHaveBeenLastCalledWith(true);

    const second = txFailure('capture', 'NotReadableError', 'capture failed (NotReadableError)');
    let settleCapture!: (failure: TxCaptureFailure | null) => void;
    txStart.mockImplementationOnce(() => new Promise((resolve) => { settleCapture = resolve; }));
    const retry = audioManager.startTx();
    expect(setTxError).toHaveBeenLastCalledWith(false);

    settleCapture(second);
    await expect(retry).resolves.toBe(second.reason);
    expect(setTxError).toHaveBeenLastCalledWith(true);
  });

  it.each([
    'capture start cancelled',
    'capture stopped before start completed',
  ])('non-failure reason %s never latches', async (reason) => {
    txStart.mockResolvedValueOnce(txFailure('cancelled', 'cancelled', reason));
    const { audioManager, setTxError } = await rig();

    await expect(audioManager.startTx()).resolves.toBe(reason);

    expect(setTxError).not.toHaveBeenCalledWith(true);
    expect(audioManager.txEnabled).toBe(false);
  });

  it('an obsolete controller attempt is not a failure: no latch, capture stopped', async () => {
    const { audioManager, setTxError } = await rig();
    let current = true;
    audioManager.setControllerBinding({
      remote: () => true, ready: () => current, epoch: () => 7,
      current: (epoch: number) => epoch === 7 && current,
      protocols: () => [], role: () => 'primary',
    });
    let settleCapture!: (failure: TxCaptureFailure | null) => void;
    txStart.mockImplementationOnce(() => new Promise((resolve) => { settleCapture = resolve; }));
    const pending = audioManager.startTx();
    current = false;
    settleCapture(null);

    await expect(pending).resolves.toBe('Удалённое управление потеряно. Подключитесь заново.');

    expect(setTxError).not.toHaveBeenCalledWith(true);
    expect(txStop).toHaveBeenCalledOnce();
    expect(audioManager.txEnabled).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it.each(['controller', 'capture'] as const)('a rejected obsolete %s attempt does not create a failure', async (obsolete) => {
    const { audioManager, setTxError } = await rig();
    let current = true;
    audioManager.setControllerBinding({
      remote: () => true, ready: () => current, epoch: () => 7,
      current: (epoch: number) => epoch === 7 && current, protocols: () => [],
      role: () => 'primary',
    });
    const failure = new Error('late capture setup failure');
    let rejectCapture!: (reason: Error) => void;
    txStart.mockImplementationOnce(() => new Promise<TxCaptureFailure | null>((_resolve, reject) => {
      rejectCapture = reject;
    }));
    const pending = audioManager.startTx();
    if (obsolete === 'controller') current = false;
    else {
      txStop.mockImplementationOnce(() => { txCaptureEpoch++; });
      audioManager.stopTx();
    }
    rejectCapture(failure);

    // An unexpected throw from an obsolete attempt is absorbed as the
    // superseded marker; it neither latches nor rejects the caller (MOR-4602).
    await expect(pending).resolves.toBe('TX MIC: capture start cancelled');
    expect(setTxError).not.toHaveBeenCalledWith(true);
    expect(audioManager.txEnabled).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it('a start refused by the controller-ready guard neither captures nor disturbs the latch', async () => {
    const { audioManager, setTxError } = await rig();
    let ready = true;
    audioManager.setControllerBinding({
      remote: () => true, ready: () => ready, epoch: () => 7,
      current: (epoch: number) => epoch === 7 && ready,
      protocols: () => [], role: () => 'primary',
    });
    const refused = txFailure('permission', 'NotAllowedError', 'permission denied');
    txStart.mockResolvedValueOnce(refused);
    await expect(audioManager.startTx()).resolves.toBe(refused.reason);
    expect(setTxError).toHaveBeenLastCalledWith(true);

    ready = false;
    const callsBefore = setTxError.mock.calls.length;
    await expect(audioManager.startTx()).resolves.toBe('Удалённое управление недоступно.');
    expect(setTxError.mock.calls).toHaveLength(callsBefore);
    expect(txStart).toHaveBeenCalledOnce();
  });
});

describe('remote TX audio admission before managed PTT', () => {
  const controllers: ManagedTxController[] = [];
  beforeEach(() => {
    vi.resetModules(); vi.useFakeTimers(); vi.clearAllMocks();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
  });
  afterEach(async () => {
    for (const controller of controllers.splice(0)) controller.dispose();
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy(); vi.useRealTimers(); vi.unstubAllGlobals();
  });

  function serverText(socket: FakeWebSocket, message: Record<string, unknown>) {
    socket.onmessage?.({ data: JSON.stringify(message) });
  }
  const ack = { type: 'audio_tx_format', codec: 'opus', sample_rate: 48000 };

  async function rig() {
    const { audioManager } = await import('../audio-manager');
    let current = true;
    audioManager.setControllerBinding({
      remote: () => true, ready: () => current, epoch: () => 7,
      current: (epoch) => epoch === 7 && current,
      protocols: () => [`rigplane-controller-v1.${'a'.repeat(64)}`],
      role: () => 'primary',
    });
    audioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    let keyed = false;
    const sendPtt = vi.fn(async (operation: 'ptt_on' | 'ptt_off') => {
      keyed = operation === 'ptt_on';
      return 'accepted' as const;
    });
    const submit = vi.fn(async (operation: 'transmit_on' | 'force_off') => {
      keyed = operation === 'transmit_on';
      return 'accepted' as const;
    });
    const controller = new ManagedTxController({
      snapshot: () => ({
        phase: keyed ? 'active' : 'idle', intent: keyed ? 'momentary' : null,
        radioTx: keyed ? 'on' : 'off', txRisk: keyed ? 'confirmed-on' : 'none', fault: null,
        faultDetail: null, fresh: true, releaseRequired: false,
        configuredSeconds: 180, remainingMs: null, lastOperation: null,
      }),
      refresh: async () => {}, invalidate: vi.fn(), setTot: async () => {},
      sendPtt, submit, startAudio: () => audioManager.startTx(),
      stopLocalAudio: () => audioManager.stopTx(),
      onAudioDied: (handler) => audioManager.onTxAudioDied(handler),
    });
    controllers.push(controller);
    return { audioManager, controller, socket, sendPtt, submit, retire: () => { current = false; } };
  }

  it('keeps positive PTT and PCM pending until the existing format acknowledgement', async () => {
    const r = await rig();
    r.controller.pttOn();
    await vi.advanceTimersByTimeAsync(0);
    expect(r.socket.sent).toContain(JSON.stringify({ type: 'audio_start', direction: 'tx' }));
    txSend?.(new ArrayBuffer(4));
    expect(r.sendPtt).not.toHaveBeenCalled();
    expect(r.socket.sent.some((frame) => frame instanceof ArrayBuffer)).toBe(false);
    serverText(r.socket, { type: 'error', message: 'audio_config: CI-V send failed' });
    await vi.advanceTimersByTimeAsync(0);
    expect(r.sendPtt).not.toHaveBeenCalled();

    serverText(r.socket, ack);
    await vi.advanceTimersByTimeAsync(0);
    expect(r.sendPtt).toHaveBeenCalledExactlyOnceWith('ptt_on');
    txSend?.(new ArrayBuffer(4));
    expect(r.socket.sent.some((frame) => frame instanceof ArrayBuffer)).toBe(true);
    expect(r.submit).not.toHaveBeenCalled();
  });

  it.each(['controller_audio_busy', 'controller_invalid', 'audio_start: TX audio unavailable'])(
    'stops refused capture through managed force_off without keying or replay: %s', async (message) => {
      const r = await rig();
      r.controller.pttOn();
      await vi.advanceTimersByTimeAsync(0);
      serverText(r.socket, { type: 'error', message });
      await vi.advanceTimersByTimeAsync(0);
      expect(r.audioManager.txEnabled).toBe(false);
      expect(txStop).toHaveBeenCalled();
      expect(r.sendPtt).not.toHaveBeenCalled();
      expect(r.submit).toHaveBeenCalledExactlyOnceWith('force_off');
      serverText(r.socket, { type: 'error', message });
      serverText(r.socket, ack);
      await vi.advanceTimersByTimeAsync(0);
      expect(r.sendPtt).not.toHaveBeenCalled();
      expect(r.submit).toHaveBeenCalledTimes(1);
    },
  );

  it('settles unknown-codec admission through managed force_off without keying or replay', async () => {
    const r = await rig();
    r.controller.pttOn();
    await vi.advanceTimersByTimeAsync(0);
    const settled = vi.fn();
    const starting = r.audioManager.startTx().then((error) => {
      settled(error);
      return error;
    });
    try {
      expect(r.socket.sent).toContain(JSON.stringify({ type: 'audio_start', direction: 'tx' }));
      txSend?.(new ArrayBuffer(4));
      expect(settled).not.toHaveBeenCalled();
      expect(r.sendPtt).not.toHaveBeenCalled();
      expect(r.socket.sent.some((frame) => frame instanceof ArrayBuffer)).toBe(false);

      serverText(r.socket, { ...ack, codec: 'unsupported' });
      await vi.advanceTimersByTimeAsync(0);
      expect(settled).toHaveBeenCalledExactlyOnceWith(expect.any(String));
      await expect(starting).resolves.not.toBeNull();
      expect(r.audioManager.txEnabled).toBe(false);
      expect(txStop).toHaveBeenCalled();
      expect(txApplyServerCodec).not.toHaveBeenCalled();
      expect(r.sendPtt).not.toHaveBeenCalled();
      expect(r.submit).toHaveBeenCalledExactlyOnceWith('force_off');
      txSend?.(new ArrayBuffer(4));
      expect(r.socket.sent.some((frame) => frame instanceof ArrayBuffer)).toBe(false);

      serverText(r.socket, { ...ack, codec: 'unsupported' });
      serverText(r.socket, ack);
      await vi.advanceTimersByTimeAsync(0);
      expect(r.sendPtt).not.toHaveBeenCalled();
      expect(r.submit).toHaveBeenCalledTimes(1);
      expect(settled).toHaveBeenCalledTimes(1);
      expect(txApplyServerCodec).not.toHaveBeenCalled();
    } finally {
      r.audioManager.stopTx();
      await starting;
    }
  });

  it('retires cancelled admission and accepts only a fresh press and its socket acknowledgement', async () => {
    const r = await rig();
    r.controller.pttOn();
    await vi.advanceTimersByTimeAsync(0);
    await r.controller.pttOff();
    r.controller.pttOn();
    await vi.advanceTimersByTimeAsync(0);
    const freshSocket = FakeWebSocket.instances.at(-1)!;
    expect(freshSocket).not.toBe(r.socket);
    freshSocket.open();
    serverText(r.socket, ack);
    await vi.advanceTimersByTimeAsync(0);
    expect(r.sendPtt).not.toHaveBeenCalled();
    serverText(freshSocket, ack);
    await vi.advanceTimersByTimeAsync(0);
    expect(r.sendPtt).toHaveBeenCalledExactlyOnceWith('ptt_on');
    await r.controller.pttOff();
    expect(r.sendPtt.mock.calls.map(([operation]) => operation)).toEqual(['ptt_on', 'ptt_off']);
    expect(r.submit).not.toHaveBeenCalled();
  });

  it.each(['returned', 'rejected'] as const)('a late %s capture failure cannot clean up a fresh PTT preparation', async (outcome) => {
    const r = await rig();
    let finish!: () => void;
    txStart.mockImplementationOnce(() => new Promise<TxCaptureFailure | null>((resolve, reject) => {
      finish = () => outcome === 'returned'
        ? resolve(txFailure('permission', 'NotAllowedError', 'permission denied'))
        : reject(new Error('late capture failure'));
    }));
    r.controller.pttOn();
    await r.controller.pttOff();
    r.controller.pttOn();
    await vi.advanceTimersByTimeAsync(0);
    const stops = txStop.mock.calls.length;
    finish();
    await vi.advanceTimersByTimeAsync(0);
    expect(txStop).toHaveBeenCalledTimes(stops);
    expect(r.audioManager.txEnabled).toBe(true);
    expect(r.sendPtt).not.toHaveBeenCalled();
    serverText(r.socket, ack);
    await vi.advanceTimersByTimeAsync(0);
    expect(r.sendPtt).toHaveBeenCalledExactlyOnceWith('ptt_on');
    await r.controller.pttOff();
    expect(r.sendPtt.mock.calls.map(([operation]) => operation)).toEqual(['ptt_on', 'ptt_off']);
    expect(r.submit).not.toHaveBeenCalled();
  });

  it('settles a pending start as a failure when the audio socket closes', async () => {
    const r = await rig();
    const starting = r.audioManager.startTx();
    await vi.advanceTimersByTimeAsync(0);
    r.socket.serverClose();
    await expect(starting).resolves.not.toBeNull();
    await vi.advanceTimersByTimeAsync(0);
    expect(r.audioManager.txEnabled).toBe(false);
    expect(r.submit).toHaveBeenCalledExactlyOnceWith('force_off');
  });

  it('does not release a pending positive after authority loss and a late acknowledgement', async () => {
    const r = await rig();
    r.controller.pttOn();
    await vi.advanceTimersByTimeAsync(0);
    r.retire();
    serverText(r.socket, ack);
    await r.controller.releaseSession();
    await vi.advanceTimersByTimeAsync(0);
    expect(r.sendPtt).not.toHaveBeenCalled();
    expect(r.audioManager.txEnabled).toBe(false);
  });

  it('uses managed force_off for a controller refusal after admission too', async () => {
    const r = await rig();
    r.controller.pttOn();
    await vi.advanceTimersByTimeAsync(0);
    serverText(r.socket, ack);
    await vi.advanceTimersByTimeAsync(0);
    expect(r.sendPtt).toHaveBeenCalledExactlyOnceWith('ptt_on');
    serverText(r.socket, { type: 'error', message: 'controller_audio_busy' });
    await vi.advanceTimersByTimeAsync(0);
    expect(r.audioManager.txEnabled).toBe(false);
    expect(r.submit).toHaveBeenCalledExactlyOnceWith('force_off');
  });
});

function rxStartMessages(ws: FakeWebSocket): Array<Record<string, unknown>> {
  return ws.sent
    .map((s) => JSON.parse(s as string) as Record<string, unknown>)
    .filter((m) => m.type === 'audio_start' && m.direction === 'rx');
}

describe('AudioManager websocket subscriptions', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllGlobals();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost:5173' });
  });

  it('sends rx audio_start when startRx is called after config already opened the websocket', async () => {
    const { audioManager } = await import('../audio-manager');
    const { setCapabilities } = await import('$lib/stores/capabilities.svelte');
    const wire = structuredClone(stateWireGoldens['IC-7610'].capabilities);
    expect(setCapabilities(validateCapabilities({
      ...wire, capabilities: [...wire.capabilities, 'lan_dual_rx_audio_routing'],
    }))).toBe(true);

    audioManager.setAudioConfig({ focus: 'main', split_stereo: true });
    const ws = FakeWebSocket.instances[0];
    ws.open();
    expect(ws.sent).toContain(JSON.stringify({ type: 'audio_config', focus: 'main', split_stereo: true }));
    ws.sent = [];

    audioManager.startRx();

    expect(rxStartMessages(ws)).toContainEqual(
      expect.objectContaining({
        type: 'audio_start',
        direction: 'rx',
        preferred_rx_codec: 'pcm16',
      }),
    );
  });

  it('sends rx audio_stop before closing an open websocket', async () => {
    const { audioManager } = await import('../audio-manager');

    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent = [];

    audioManager.stopRx();

    expect(ws.sent).toContain(JSON.stringify({ type: 'audio_stop', direction: 'rx' }));
  });

  it('requests opus when AudioDecoder is available', async () => {
    vi.stubGlobal('AudioDecoder', class {});
    const { audioManager } = await import('../audio-manager');

    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();

    expect(rxStartMessages(ws)).toContainEqual(
      expect.objectContaining({
        type: 'audio_start',
        direction: 'rx',
        preferred_rx_codec: 'opus',
      }),
    );
  });

  it('requests pcm16 inside the Tauri shell even when AudioDecoder is available', async () => {
    vi.stubGlobal('AudioDecoder', class {});
    vi.stubGlobal('__TAURI_INTERNALS__', {});
    const { audioManager } = await import('../audio-manager');

    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();

    expect(rxStartMessages(ws)).toContainEqual(
      expect.objectContaining({
        type: 'audio_start',
        direction: 'rx',
        preferred_rx_codec: 'pcm16',
      }),
    );
  });
});

describe('AudioManager audio_stats uplink (MOR-585)', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllGlobals();
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost:5173' });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function statsMessages(ws: FakeWebSocket): unknown[] {
    return ws.sent
      .map((s) => JSON.parse(s as string))
      .filter((m) => m.type === 'audio_stats');
  }

  it('reports safe capture failure immediately over the existing RX socket without TX admission', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent = [];
    txCaptureFailureCategory = 'NotFoundError';
    txStart.mockResolvedValueOnce(txFailure('device-missing', 'NotFoundError', 'no microphone found'));
    try {
      await expect(audioManager.startTx()).resolves.toBe('no microphone found');
      expect(statsMessages(ws)).toContainEqual(expect.objectContaining({
        microphoneCaptureError: 'NotFoundError',
      }));
      expect(ws.sent.some(s => typeof s === 'string' && JSON.parse(s).direction === 'tx')).toBe(false);
      expect(audioManager.txEnabled).toBe(false);
      expect(FakeWebSocket.instances).toHaveLength(1);
    } finally {
      txCaptureFailureCategory = null;
      audioManager.stopRx();
    }
  });

  it('sends periodic audio_stats with player counters while RX is active', async () => {
    const { audioManager } = await import('../audio-manager');

    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent = [];

    vi.advanceTimersByTime(1500);
    expect(statsMessages(ws)).toEqual([{
      type: 'audio_stats',
      underruns: 3,
      buffer_depth_ms: 140,
      dropped_frames: 2,
      playback,
      microphoneCaptureError: null,
      rxSilentWhileFed: false,
      rxSession: {
        schemaVersion: 1,
        attach: {
          contextState: playback.contextState, sampleRate: playback.sampleRate,
          sinkSelection: 'unsupported', sinkClass: 'unknown',
        },
        recentStops: [],
        stopCount: 0,
      },
    }]);

    vi.advanceTimersByTime(3000);
    expect(statsMessages(ws).length).toBe(3);  // low rate: one per 1.5 s

    audioManager.stopRx();
  });

  it('notifies only an actual resume rejection, deduplicates it, and clears on a new session', async () => {
    const { audioManager } = await import('../audio-manager');
    const notify = vi.fn();
    audioManager.setOperatorNotifier(notify);
    audioManager.startRx();
    FakeWebSocket.instances[0].open();
    vi.advanceTimersByTime(4500);
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith('error', expect.not.stringContaining('NotAllowedError'), 'rxAudioResumeFailed');
    playback.resumeOutcome = 'pending';
    playback.lastResumeError = null as any;
    vi.advanceTimersByTime(1500);
    playback.resumeOutcome = 'rejected';
    playback.lastResumeError = 'NotAllowedError';
    vi.advanceTimersByTime(1500);
    expect(notify).toHaveBeenCalledTimes(1);
    playback.contextState = 'running';
    vi.advanceTimersByTime(1500);
    expect(notify).toHaveBeenCalledTimes(1);
    playback.contextState = 'suspended';
    audioManager.stopRx();
    vi.advanceTimersByTime(3000);
    expect(notify).toHaveBeenCalledTimes(1);
    audioManager.startRx();
    FakeWebSocket.instances.at(-1)!.open();
    vi.advanceTimersByTime(1500);
    expect(notify).toHaveBeenCalledTimes(2);
    audioManager.stopRx();
  });

  it('does not send audio_stats when only TX is active', async () => {
    const { audioManager } = await import('../audio-manager');

    await audioManager.startTx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent = [];

    vi.advanceTimersByTime(5000);
    expect(statsMessages(ws)).toEqual([]);

    audioManager.stopTx();
  });

  it('clears the stats timer on close — no timer leak after stopRx', async () => {
    const { audioManager } = await import('../audio-manager');

    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();

    audioManager.stopRx();
    ws.sent = [];
    vi.advanceTimersByTime(10000);
    expect(statsMessages(ws)).toEqual([]);
    expect(vi.getTimerCount()).toBe(0);
  });

});

describe('AudioManager reconnect coalescing (MOR-924)', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllGlobals();
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost:5173' });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('re-sends audio_start with the SAME stable client_id after a server-side reconnect', async () => {
    const { audioManager } = await import('../audio-manager');

    // Initial RX subscribe.
    audioManager.startRx();
    const first = FakeWebSocket.instances[0];
    first.open();
    const firstStart = rxStartMessages(first);
    expect(firstStart).toHaveLength(1);
    const clientId = firstStart[0].client_id;
    // Identity must be a non-empty stable token sent on the wire.
    expect(typeof clientId).toBe('string');
    expect(clientId).not.toBe('');

    // Server drops the socket (soft_reconnect / audio re-arm). The manager
    // schedules a backoff reconnect.
    first.serverClose();
    expect(FakeWebSocket.instances).toHaveLength(1);
    vi.advanceTimersByTime(600); // > BACKOFF_MIN
    expect(FakeWebSocket.instances).toHaveLength(2);

    // The reconnected socket opens and must re-subscribe with the SAME
    // identity so the broadcaster can drop the prior zombie subscription
    // (instead of fanning RX out to two subscribers — the silent-audio bug).
    const second = FakeWebSocket.instances[1];
    second.open();
    const secondStart = rxStartMessages(second);
    expect(secondStart).toHaveLength(1);
    expect(secondStart[0].client_id).toBe(clientId);

    audioManager.stopRx();
  });
});


describe('AudioManager TX failure notifications (MOR-1783)', () => {
  const notifyOperator = vi.fn();

  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllGlobals();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost:5173' });
    vi.clearAllMocks();
  });

  function serverText(ws: FakeWebSocket, msg: Record<string, unknown>): void {
    ws.onmessage?.({ data: JSON.stringify(msg) });
  }

  /** Import the module and inject a spy in place of the operator notifier
   *  frontend-runtime.ts wires in production. */
  async function withNotifier() {
    const { audioManager } = await import('../audio-manager');
    audioManager.setOperatorNotifier(notifyOperator);
    return audioManager;
  }

  it.each([false, true])('reports a refused RX start once and preserves TX=%s', async (txActive) => {
    const audioManager = await withNotifier();
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    if (txActive) await audioManager.startTx();
    ws.sent = [];

    const refusal = {
      type: 'error',
      message: 'audio_start: RX audio failed to start: native device private detail',
    };
    serverText(ws, refusal);
    serverText(ws, refusal);

    // A frame with no category gets the unclassified advice (MOR-5389).
    expect(notifyOperator).toHaveBeenCalledTimes(1);
    expect(notifyOperator).toHaveBeenCalledWith(
      'error', expect.not.stringContaining('private detail'), 'rxAudioStartFailedOther',
    );
    expect(audioManager.rxEnabled).toBe(false);
    expect(audioManager.txEnabled).toBe(txActive);
    expect(rxStop).toHaveBeenCalledTimes(1);
    expect(ws.sent).toContain(JSON.stringify({ type: 'audio_stop', direction: 'rx' }));
    expect(txStop).not.toHaveBeenCalled();

    rxStart.mockClear();
    audioManager.startRx();
    expect(audioManager.rxEnabled).toBe(true);
    expect(rxStart).toHaveBeenCalledTimes(1);
    audioManager.stopRx();
    if (txActive) audioManager.stopTx();
  });

  it('server TX refusal raises one txAudioServerUnavailable banner and releases TX through the died path', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const audioManager = await withNotifier();
    const died = vi.fn();
    audioManager.onTxAudioDied(died);
    await audioManager.startTx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent = [];

    serverText(ws, { type: 'error', message: 'audio_start: TX audio unavailable' });

    expect(notifyOperator).toHaveBeenCalledTimes(1);
    expect(notifyOperator).toHaveBeenCalledWith(
      'error', expect.any(String), 'txAudioServerUnavailable',
    );
    expect(died).toHaveBeenCalledTimes(1);
    expect(audioManager.txEnabled).toBe(false);
    expect(ws.sent).toContain(JSON.stringify({ type: 'audio_stop', direction: 'tx' }));
  });

  it('ignores audio-WS error envelopes that are not the TX refusal', async () => {
    const audioManager = await withNotifier();
    await audioManager.startTx();
    const ws = FakeWebSocket.instances[0];
    ws.open();

    serverText(ws, { type: 'error', message: 'audio_config: CI-V send failed' });
    serverText(ws, {
      type: 'error',
      message: "audio_config: invalid focus 'both'; expected one of ['main', 'sub']",
    });
    serverText(ws, { type: 'error', message: 'something else entirely' });

    expect(notifyOperator).not.toHaveBeenCalled();
    expect(audioManager.txEnabled).toBe(true);
    audioManager.stopTx();
  });

  it.each([
    [txFailure('permission', 'NotAllowedError', 'permission denied'), 'txAudioMicPermissionDenied'],
    [txFailure('unsupported', 'capture-unsupported', 'microphone capture not supported'), 'txAudioCaptureUnsupported'],
    [txFailure('insecure-context', 'insecure-context', 'insecure context'), 'txAudioInsecureContext'],
    [txFailure('device-missing', 'NotFoundError', 'no microphone found'), 'txAudioMicMissing'],
    [txFailure('capture', 'NotReadableError', 'capture failed (NotReadableError)'), 'txAudioStartFailed'],
    [txFailure('capture', 'OverconstrainedError', 'capture failed (OverconstrainedError)'), 'txAudioStartFailed'],
    [txFailure('capture', 'AbortError', 'capture failed (AbortError)'), 'txAudioStartFailed'],
    [txFailure('capture', 'unknown', 'capture failed (unknown)'), 'txAudioStartFailed'],
    [txFailure('unsupported', 'pcm-unsupported', 'PCM capture not supported'), 'txAudioCaptureUnsupported'],
    [txFailure('sample-rate', 'sample-rate', 'unsupported mic sample rate 48000 Hz'), 'txAudioSampleRateUnsupported'],
    [txFailure('device-lost', 'track-ended', 'microphone track ended'), 'txAudioDeviceLost'],
    [txFailure('encoder', 'encoder-configure', 'encoder configure failed: boom'), 'txAudioEncoderFailed'],
  ])('local startTx failure %s/%s raises the %s banner with the reason param', async (failure, code) => {
    txStart.mockResolvedValueOnce(failure);
    const audioManager = await withNotifier();

    await expect(audioManager.startTx()).resolves.toBe(failure.reason);

    expect(notifyOperator).toHaveBeenCalledTimes(1);
    expect(notifyOperator).toHaveBeenCalledWith(
      'error', `TX audio failed to start: ${failure.reason}`, code, { reason: failure.reason },
    );
    expect(audioManager.txEnabled).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it('an unexpected throw from the capture start becomes a typed failure banner, not a rejection', async () => {
    txStart.mockRejectedValueOnce(new Error('boom'));
    const audioManager = await withNotifier();

    await expect(audioManager.startTx()).resolves.toBe('Error: boom');

    expect(notifyOperator).toHaveBeenCalledTimes(1);
    expect(notifyOperator).toHaveBeenCalledWith(
      'error', 'TX audio failed to start: Error: boom', 'txAudioStartFailed', { reason: 'Error: boom' },
    );
    expect(audioManager.txEnabled).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it.each([
    'capture start cancelled',
    'capture stopped before start completed',
  ])('operator cancellation %s raises no banner', async (reason) => {
    const logInfo = vi.spyOn(console, 'log').mockImplementation(() => {});
    txStart.mockResolvedValueOnce(txFailure('cancelled', 'cancelled', reason));
    const audioManager = await withNotifier();

    await expect(audioManager.startTx()).resolves.toBe(reason);

    expect(notifyOperator).not.toHaveBeenCalled();
    expect(logInfo).toHaveBeenCalledWith(expect.stringContaining(reason));
    expect(audioManager.txEnabled).toBe(false);
  });

  it('mid-TX capture death raises one typed banner and fires the died path', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const audioManager = await withNotifier();
    const died = vi.fn();
    audioManager.onTxAudioDied(died);
    await audioManager.startTx();
    FakeWebSocket.instances[0].open();

    txCaptureDied?.(txFailure('device-lost', 'track-ended', 'microphone track ended'));

    expect(notifyOperator).toHaveBeenCalledTimes(1);
    expect(notifyOperator).toHaveBeenCalledWith(
      'error', 'TX audio failed: microphone track ended', 'txAudioDeviceLost',
      { reason: 'microphone track ended' },
    );
    expect(died).toHaveBeenCalledTimes(1);
    expect(audioManager.txEnabled).toBe(false);
  });

  it.each<[TxCaptureFailureCode, string, string, string]>([
    ['encoder', 'encoder-error', 'encoder error: boom', 'txAudioEncoderFailed'],
    ['sample-rate', 'sample-rate', 'unsupported mic sample rate 44100 Hz', 'txAudioSampleRateUnsupported'],
    ['device-lost', 'track-ended', 'microphone track ended', 'txAudioDeviceLost'],
  ])('mid-TX %s/%s death raises the distinct %s banner', async (code, category, reason, toastCode) => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const audioManager = await withNotifier();
    await audioManager.startTx();
    FakeWebSocket.instances[0].open();

    txCaptureDied?.(txFailure(code, category, reason));

    expect(notifyOperator).toHaveBeenCalledTimes(1);
    expect(notifyOperator).toHaveBeenCalledWith(
      'error', `TX audio failed: ${reason}`, toastCode, { reason },
    );
    expect(audioManager.txEnabled).toBe(false);
  });

  it('capture death while TX is not enabled raises no banner', async () => {
    const audioManager = await withNotifier();

    txCaptureDied?.(txFailure('device-lost', 'track-ended', 'microphone track ended'));

    expect(notifyOperator).not.toHaveBeenCalled();
    expect(audioManager.txEnabled).toBe(false);
  });

  it('raises no banner and does not throw when no notifier is injected', async () => {
    const { audioManager } = await import('../audio-manager');
    const failure = txFailure('permission', 'NotAllowedError', 'permission denied');
    txStart.mockResolvedValueOnce(failure);

    await expect(audioManager.startTx()).resolves.toBe(failure.reason);

    expect(audioManager.txEnabled).toBe(false);
  });
});


describe('AudioManager credential-free WebSockets', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'radio.example.test' });
    localStorage.clear();
  });

  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.stopRx();
    vi.restoreAllMocks();
    localStorage.clear();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('ignores stored application tokens on initial RX and each reconnect', async () => {
    const { audioManager } = await import('../audio-manager');
    for (const token of ['synthetic +&?=#/ token', 'synthetic-rotated', null]) {
      if (token) localStorage.setItem('rigplane-auth-token', token);
      else localStorage.removeItem('rigplane-auth-token');
      if (!FakeWebSocket.instances.length) audioManager.startRx();
      else {
        FakeWebSocket.instances.at(-1)!.serverClose();
        await vi.advanceTimersByTimeAsync(1000);
      }
      const socket = FakeWebSocket.instances.at(-1)!;
      const url = new URL(socket.url);
      expect(url.origin).toBe('wss://radio.example.test');
      expect(url.pathname).toBe('/api/v1/audio');
      expect(url.searchParams.getAll('token')).toEqual([]);
      socket.open();
    }
  });

  it('does not log the error event carrying the socket URL', async () => {
    const errorLog = vi.spyOn(console, 'error').mockImplementation(() => {});
    localStorage.setItem('rigplane-auth-token', 'synthetic-private');
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.onerror?.({ target: socket });
    expect(errorLog).toHaveBeenCalledWith('[audio-ws] error');
    expect(JSON.stringify(errorLog.mock.calls)).not.toContain('synthetic-private');
  });

  it('keeps initial and reconnected anonymous RX token-free', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    FakeWebSocket.instances[0].serverClose();
    await vi.advanceTimersByTimeAsync(500);
    expect(FakeWebSocket.instances.map((socket) => socket.url)).toEqual([
      'wss://radio.example.test/api/v1/audio',
      'wss://radio.example.test/api/v1/audio',
    ]);
  });
});

describe('local controller session audio', () => {
  const sessionKey = 'b'.repeat(64);

  beforeEach(() => {
    vi.resetModules(); vi.useFakeTimers(); vi.clearAllMocks();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
  });
  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy(); vi.useRealTimers(); vi.unstubAllGlobals();
  });

  function localBinding(state: { ready: boolean; current: boolean }) {
    return {
      remote: () => false,
      ready: () => state.ready,
      epoch: () => 7,
      current: (epoch: number) => epoch === 7 && state.current,
      protocols: () => (state.ready ? [`rigplane-controller-v1.${sessionKey}`] : []),
      role: (): ControllerRole => 'primary',
    };
  }

  it('fails session-attached TX audio when the session dies with the socket', async () => {
    const { audioManager } = await import('../audio-manager');
    const state = { ready: true, current: true };
    audioManager.setControllerBinding(localBinding(state));
    audioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    const starting = audioManager.startTx();
    await vi.advanceTimersByTimeAsync(0);
    socket.onmessage?.({ data: JSON.stringify({ type: 'audio_tx_format', codec: 'opus', sample_rate: 48000 }) });
    await starting;
    expect(audioManager.txEnabled).toBe(true);
    const died = vi.fn();
    audioManager.onTxAudioDied(died);
    state.current = false;
    socket.serverClose();
    expect(audioManager.txEnabled).toBe(false);
    expect(txStop).toHaveBeenCalled();
    expect(died).toHaveBeenCalledOnce();
  });

  it('keeps TX audio across a session-healthy socket drop and resumes on reconnect', async () => {
    const { audioManager } = await import('../audio-manager');
    const state = { ready: true, current: true };
    audioManager.setControllerBinding(localBinding(state));
    audioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    const starting = audioManager.startTx();
    await vi.advanceTimersByTimeAsync(0);
    socket.onmessage?.({ data: JSON.stringify({ type: 'audio_tx_format', codec: 'opus', sample_rate: 48000 }) });
    await starting;
    socket.serverClose();
    expect(audioManager.txEnabled).toBe(true);
    await vi.advanceTimersByTimeAsync(500);
    const resumed = FakeWebSocket.instances[1];
    resumed.open();
    expect(resumed.sent.some((raw) => {
      const msg = JSON.parse(raw as string);
      return msg.type === 'audio_start' && msg.direction === 'tx';
    })).toBe(true);
  });

  it('defers the audio socket while a lost local session is re-acquired', async () => {
    const { audioManager } = await import('../audio-manager');
    const state = { ready: false, current: false };
    audioManager.setControllerBinding(localBinding(state));
    audioManager.startRx();
    expect(audioManager.rxEnabled).toBe(true);
    expect(FakeWebSocket.instances).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(600);
    expect(FakeWebSocket.instances).toHaveLength(0);
    state.ready = true;
    state.current = true;
    await vi.advanceTimersByTimeAsync(2000);
    const socket = FakeWebSocket.instances[0];
    expect(socket.protocols).toEqual([`rigplane-controller-v1.${sessionKey}`]);
    socket.open();
    expect(socket.sent.some((raw) => {
      const msg = JSON.parse(raw as string);
      return msg.type === 'audio_start' && msg.direction === 'rx';
    })).toBe(true);
  });
});


describe('AudioManager RX session diagnostics (MOR-5732)', () => {
  const notify = vi.fn();

  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllGlobals();
    vi.useFakeTimers();
    vi.clearAllMocks();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'http:', host: 'laptop.remote.test' });
    // The shared playback object is mutated by earlier describes; pin the
    // canonical "playing fine" session for every test here.
    Object.assign(playback, {
      schemaVersion: 1, contextState: 'running', sampleRate: 48000,
      receivedFrames: 100, validFrames: 100, decodedFrames: 98, pcmPeak: 20,
      scheduledFrames: 96, suspendedDrops: 0, resumeOutcome: 'resolved', lastResumeError: null,
    });
    rxOutputSink.mockReturnValue({ selection: 'supported', sinkClass: 'non_default' });
  });

  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  function sentMessages(ws: FakeWebSocket): Record<string, any>[] {
    return ws.sent.map((s) => JSON.parse(s as string) as Record<string, any>);
  }

  function statsMessages(ws: FakeWebSocket): Record<string, any>[] {
    return sentMessages(ws).filter((m) => m.type === 'audio_stats');
  }

  it('records the attach facts and uplinks them on attach and on every stats tick', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    // On attach (socket open) the record leaves immediately, not on the timer.
    const immediate = statsMessages(ws);
    expect(immediate).toHaveLength(1);
    expect(immediate[0].rxSession).toEqual({
      schemaVersion: 1,
      attach: {
        contextState: 'running', sampleRate: 48000,
        sinkSelection: 'supported', sinkClass: 'non_default',
      },
      recentStops: [],
      stopCount: 0,
    });
    // And every periodic low-rate tick carries it while RX is active.
    vi.advanceTimersByTime(3000);
    const all = statsMessages(ws);
    expect(all).toHaveLength(3);
    expect(all[2].rxSession.attach).toEqual(immediate[0].rxSession.attach);
    audioManager.stopRx();
  });

  it('records a user stop with the pre-stop counters ahead of audio_stop', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent = [];
    audioManager.stopRx();
    const sent = sentMessages(ws);
    expect(sent.map((m) => m.type)).toEqual(['audio_stats', 'audio_stop']);
    expect(sent[0].rxSession.recentStops).toEqual([{
      seq: 1,
      originator: 'user_toggle',
      contextState: 'running',
      sampleRate: 48000,
      resumeOutcome: 'resolved',
      lastResumeError: null,
      receivedFrames: 100,
      validFrames: 100,
      decodedFrames: 98,
      scheduledFrames: 96,
      droppedFrames: 2,
      suspendedDrops: 0,
      underruns: 3,
    }]);
    expect(sent[0].rxSession.stopCount).toBe(1);
    expect(audioManager.rxEnabled).toBe(false);
  });

  it('records an automatic resource-driver stop as route_change', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent = [];
    audioManager.stopRx({ automatic: true });
    const stops = statsMessages(ws).at(-1)?.rxSession.recentStops;
    expect(stops).toHaveLength(1);
    expect(stops[0].originator).toBe('route_change');
  });

  it('records a station refusal frame as server_refusal', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent = [];
    ws.onmessage?.({
      data: JSON.stringify({
        type: 'error',
        message: 'audio_start: RX audio failed to start: refused',
        reason: 'radio_not_connected',
      }),
    });
    expect(audioManager.rxEnabled).toBe(false);
    const stops = statsMessages(ws).at(-1)?.rxSession.recentStops;
    expect(stops).toHaveLength(1);
    expect(stops[0].originator).toBe('server_refusal');
  });

  it('records teardown as page_unload', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent = [];
    audioManager.destroy();
    const stops = statsMessages(ws).at(-1)?.rxSession.recentStops;
    expect(stops).toHaveLength(1);
    expect(stops[0].originator).toBe('page_unload');
  });

  it('keeps the stop ring bounded while stopCount keeps counting', async () => {
    const { audioManager } = await import('../audio-manager');
    let lastWs: FakeWebSocket | undefined;
    for (let i = 0; i < 7; i++) {
      audioManager.startRx();
      lastWs = FakeWebSocket.instances.at(-1);
      lastWs!.open();
      audioManager.stopRx();
    }
    const session = statsMessages(lastWs!).at(-1)?.rxSession;
    expect(session.stopCount).toBe(7);
    expect(session.recentStops.map((s: any) => s.seq)).toEqual([4, 5, 6, 7]);
    // One JSON message, no per-episode growth beyond the ring.
    for (let i = 0; i < 20; i++) {
      audioManager.startRx();
      FakeWebSocket.instances.at(-1)!.open();
      audioManager.stopRx();
    }
    const later = statsMessages(FakeWebSocket.instances.at(-1)!).at(-1)?.rxSession;
    expect(later.stopCount).toBe(27);
    expect(later.recentStops).toHaveLength(4);
  });

  it('tells the operator once per episode when frames arrive but nothing is scheduled', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setOperatorNotifier(notify);
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    // Baseline interval: no previous sample — never on page load.
    vi.advanceTimersByTime(1500);
    expect(notify).not.toHaveBeenCalled();
    // Frames keep arriving, the schedule stays flat: the episode opens.
    playback.receivedFrames = 150;
    vi.advanceTimersByTime(1500);
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error',
      'Audio is arriving but this computer is not playing it: playback is stalled.',
      'rxAudioSilentStalled',
    );
    // The episode continues — still one message.
    playback.receivedFrames = 200;
    vi.advanceTimersByTime(3000);
    expect(notify).toHaveBeenCalledTimes(1);
    // The schedule moves again: the episode ends quietly.
    playback.receivedFrames = 260;
    playback.scheduledFrames = 250;
    vi.advanceTimersByTime(1500);
    expect(notify).toHaveBeenCalledTimes(1);
    // Normal playback never raises it.
    playback.receivedFrames = 320;
    playback.scheduledFrames = 310;
    vi.advanceTimersByTime(3000);
    expect(notify).toHaveBeenCalledTimes(1);
    audioManager.stopRx();
  });

  it('names the suspended output when the context is suspended', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setOperatorNotifier(notify);
    playback.contextState = 'suspended';
    audioManager.startRx();
    FakeWebSocket.instances[0].open();
    vi.advanceTimersByTime(1500);
    expect(notify).not.toHaveBeenCalled();
    playback.receivedFrames = 150;
    vi.advanceTimersByTime(1500);
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error',
      'Audio is arriving but this computer is not playing it: the audio output is suspended.',
      'rxAudioSilentSuspended',
    );
    audioManager.stopRx();
  });

  it('carries only closed typed fields — no sink id, label or free text', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    audioManager.stopRx();
    const session = statsMessages(ws).map((m) => m.rxSession).at(-1);
    expect(Object.keys(session).sort()).toEqual(['attach', 'recentStops', 'schemaVersion', 'stopCount']);
    expect(Object.keys(session.attach).sort())
      .toEqual(['contextState', 'sampleRate', 'sinkClass', 'sinkSelection']);
    expect(Object.keys(session.recentStops[0]).sort()).toEqual([
      'contextState', 'decodedFrames', 'droppedFrames', 'lastResumeError', 'originator',
      'receivedFrames', 'resumeOutcome', 'sampleRate', 'scheduledFrames', 'seq',
      'suspendedDrops', 'underruns', 'validFrames',
    ]);
    const raw = JSON.stringify(session);
    expect(raw).toContain('non_default');
    for (const leak of ['sinkId', 'label', 'deviceId', 'must-not-leak', 'message']) {
      expect(raw).not.toContain(leak);
    }
  });
});

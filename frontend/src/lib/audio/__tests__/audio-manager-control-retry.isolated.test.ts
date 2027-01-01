/**
 * MOR-6805: a pending audio retry runs at once when the page's control
 * channel is back, instead of waiting for its backoff tick.
 *
 * Only HTTP/WebSocket and audio hardware are faked (FakeWebSocket through
 * the real transport factory); the controller binding is staged by hand.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ControllerRole } from '../../transport/message-transport';
import type { RecoveryOutcome } from '../../transport/controller-client';
import type { RxAudioFocus, RxPlaybackDiagnostics, RxPlayer } from '../rx-player';

const playback: RxPlaybackDiagnostics = {
  schemaVersion: 1, contextState: 'running', sampleRate: 48000, receivedFrames: 0,
  validFrames: 0, decodedFrames: 0, pcmPeak: null, scheduledFrames: 0, suspendedDrops: 0,
  resumeOutcome: 'resolved', lastResumeError: null,
};

type ConsumedRxPlayer = Pick<RxPlayer,
  'feed' | 'start' | 'stop' | 'flush' | 'setJitterBounds' | 'stats' | 'diagnosticSnapshot'
  | 'setFocus' | 'setSplitStereo' | 'setChannelGainDb'
  | 'focus' | 'splitStereo' | 'mainGainDb' | 'subGainDb' | 'volume'>;

vi.mock('../rx-player', () => ({
  RxPlayer: class implements ConsumedRxPlayer {
    feed = vi.fn(() => true);
    start = vi.fn();
    stop = vi.fn();
    flush = vi.fn();
    setJitterBounds = vi.fn();
    stats = vi.fn((): ReturnType<RxPlayer['stats']> => ({
      underruns: 0, bufferDepthMs: 0, droppedFrames: 0, playback,
    }));
    diagnosticSnapshot = vi.fn(() => null);
    setFocus = vi.fn();
    setSplitStereo = vi.fn();
    setChannelGainDb = vi.fn();
    get focus(): RxAudioFocus { return 'both'; }
    get splitStereo() { return false; }
    get mainGainDb() { return 0; }
    get subGainDb() { return 0; }
    get volume() { return 1; }
    set volume(_value: number) {}
  },
}));

vi.mock('../tx-mic', () => ({
  TxMic: class {
    start = vi.fn(async () => null);
    stop = vi.fn();
    applyServerCodec = vi.fn(() => ({ switched: false, error: null }));
    get active() { return true; }
    get lastCaptureFailureCategory() { return null; }
    get inputFacts() { return null; }
    get captureEpoch() { return 0; }
    static supported() { return true; }
    constructor(_send: unknown, _onCaptureDied?: unknown) {}
  },
}));

vi.mock('../../stores/connection.svelte', () => ({
  setAudioConnected: vi.fn(),
}));

vi.mock('../../stores/rx-silence.svelte', () => ({
  setRxAudioStreaming: vi.fn(),
}));

vi.mock('../../stores/audio.svelte', () => ({
  setRxEnabled: vi.fn(),
  setTxEnabled: vi.fn(),
  setTxCodecFallback: vi.fn(),
  setRxError: vi.fn(),
  setRxAttemptFailed: vi.fn(),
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

  /** Simulate the server dropping this socket: fires onclose so the
   *  manager's reconnect path runs. */
  serverClose(code = 1006, reason = 'rearm') {
    this.readyState = 3;
    this.onclose?.({ code, reason });
  }
}

const KEY = 'a'.repeat(64);

/** A remote controller binding with staged readiness and probe verdicts. */
function stageBinding(verdict?: () => Promise<RecoveryOutcome>) {
  let ready = true;
  let current = true;
  const recover = vi.fn(async (): Promise<RecoveryOutcome> => verdict?.() ?? true);
  const binding = {
    remote: () => true,
    ready: () => ready,
    epoch: () => 7,
    current: (epoch: number) => epoch === 7 && current,
    protocols: () => [`rigplane-controller-v1.${KEY}`],
    role: (): ControllerRole => 'primary',
    recover,
    attached: vi.fn(),
  };
  return {
    binding,
    recover,
    setReady(next: boolean) { ready = next; },
    setCurrent(next: boolean) { current = next; },
  };
}

describe('AudioManager control-connected retry (MOR-6805)', () => {
  beforeEach(() => {
    vi.resetModules(); vi.clearAllMocks(); vi.useFakeTimers();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
  });

  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.unstubAllGlobals(); vi.useRealTimers();
  });

  it('a. a pending ordinary retry connects at once on control connected, and not again at its tick', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setControllerBinding(stageBinding().binding);
    audioManager.startRx();
    const first = FakeWebSocket.instances[0]!;
    first.open();
    first.sent = [];
    first.serverClose();
    expect(FakeWebSocket.instances).toHaveLength(1);

    audioManager.notifyControlConnected();

    expect(FakeWebSocket.instances).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(20000);
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it('b. a pending recovery probe runs now; an inconclusive verdict schedules the next one, with no upgrade before a verdict', async () => {
    const { audioManager } = await import('../audio-manager');
    const staged = stageBinding(() => Promise.resolve<RecoveryOutcome>('inconclusive'));
    audioManager.setControllerBinding(staged.binding);
    audioManager.startRx();
    const first = FakeWebSocket.instances[0]!;
    // Never opened: the keyed refusal probes the stored grant, gets no
    // verdict, and schedules a recovery probe.
    first.serverClose();
    await vi.advanceTimersByTimeAsync(0);
    expect(staged.recover).toHaveBeenCalledTimes(1);
    expect(FakeWebSocket.instances).toHaveLength(1);

    audioManager.notifyControlConnected();
    await vi.advanceTimersByTimeAsync(0);

    // The probe ran now, not at its tick — and the still-verdictless grant
    // was not sent: no new socket.
    expect(staged.recover).toHaveBeenCalledTimes(2);
    expect(FakeWebSocket.instances).toHaveLength(1);

    // The inconclusive verdict scheduled the next probe; advancing past
    // several backoffs still sends nothing without a verdict.
    await vi.advanceTimersByTimeAsync(10000);
    expect(staged.recover.mock.calls.length).toBeGreaterThan(2);
    expect(FakeWebSocket.instances).toHaveLength(1);

    // The station answers and still holds the grant: only now does the
    // audio upgrade go out.
    staged.recover.mockResolvedValue(true);
    await vi.advanceTimersByTimeAsync(30000);
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it('c1. nothing pending: a connected control channel alone opens nothing', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setControllerBinding(stageBinding().binding);
    audioManager.startRx();
    audioManager.notifyControlConnected();
    expect(FakeWebSocket.instances).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(20000);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('c2. a recovery in flight settles by itself', async () => {
    const { audioManager } = await import('../audio-manager');
    const staged = stageBinding();
    let resolveProbe!: (outcome: RecoveryOutcome) => void;
    staged.recover.mockImplementationOnce(() => new Promise<RecoveryOutcome>((resolve) => {
      resolveProbe = resolve;
    }));
    audioManager.setControllerBinding(staged.binding);
    audioManager.startRx();
    // Never opened: the keyed refusal starts a recovery that stays in flight.
    FakeWebSocket.instances[0]!.serverClose();
    await vi.advanceTimersByTimeAsync(0);
    expect(staged.recover).toHaveBeenCalledTimes(1);
    audioManager.notifyControlConnected();
    expect(FakeWebSocket.instances).toHaveLength(1);
    resolveProbe(true);
    await vi.advanceTimersByTimeAsync(1000);
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it('c3. a stopped recovery stays down', async () => {
    const { audioManager } = await import('../audio-manager');
    const stopped = stageBinding(() => Promise.resolve<RecoveryOutcome>({ stopped: 'unanswered' } as const));
    audioManager.setControllerBinding(stopped.binding);
    audioManager.startRx();
    FakeWebSocket.instances[0]!.serverClose();
    await vi.advanceTimersByTimeAsync(0);
    expect(stopped.recover).toHaveBeenCalledTimes(1);
    audioManager.notifyControlConnected();
    await vi.advanceTimersByTimeAsync(20000);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('c4. an explicit stop clears the pending retry', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setControllerBinding(stageBinding().binding);
    audioManager.startRx();
    FakeWebSocket.instances[0]!.open();
    FakeWebSocket.instances[0]!.serverClose();
    expect(FakeWebSocket.instances).toHaveLength(1);
    audioManager.stopRx();
    audioManager.notifyControlConnected();
    await vi.advanceTimersByTimeAsync(20000);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('c5. a destroyed manager stays down', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setControllerBinding(stageBinding().binding);
    audioManager.startRx();
    FakeWebSocket.instances[0]!.open();
    FakeWebSocket.instances[0]!.serverClose();
    expect(FakeWebSocket.instances).toHaveLength(1);
    audioManager.destroy();
    audioManager.notifyControlConnected();
    await vi.advanceTimersByTimeAsync(20000);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('d. two control-connected transitions in a row open no second socket', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setControllerBinding(stageBinding().binding);
    audioManager.startRx();
    FakeWebSocket.instances[0]!.open();
    FakeWebSocket.instances[0]!.serverClose();
    expect(FakeWebSocket.instances).toHaveLength(1);

    audioManager.notifyControlConnected();
    audioManager.notifyControlConnected();

    expect(FakeWebSocket.instances).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(20000);
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it('e. the close-path timer clears itself before connect() so a not-ready controller does not block the next retry', async () => {
    const { audioManager } = await import('../audio-manager');
    let ready = true;
    audioManager.setControllerBinding({
      remote: () => false, ready: () => ready, epoch: () => 7,
      current: (epoch: number) => epoch === 7 && ready,
      protocols: () => [], role: (): ControllerRole => 'primary',
    });
    audioManager.startRx();
    const first = FakeWebSocket.instances[0]!;
    first.open();
    // The session is lost together with the socket: the close path defers
    // the retry onto its timer.
    ready = false;
    first.serverClose();
    expect(FakeWebSocket.instances).toHaveLength(1);

    // The timer fired while the controller was still not ready; the next
    // retry must still happen once it is.
    await vi.advanceTimersByTimeAsync(500);
    expect(FakeWebSocket.instances).toHaveLength(1);
    ready = true;
    await vi.advanceTimersByTimeAsync(1000);
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it('f. transmit demand alone is not started by the transition', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setControllerBinding({
      remote: () => false, ready: () => true, epoch: () => 7,
      current: (epoch: number) => epoch === 7,
      protocols: () => [], role: (): ControllerRole => 'primary',
    });
    await audioManager.startTx();
    expect(audioManager.txEnabled).toBe(true);
    expect(FakeWebSocket.instances).toHaveLength(1);

    FakeWebSocket.instances[0]!.serverClose();
    audioManager.notifyControlConnected();
    expect(FakeWebSocket.instances).toHaveLength(1);

    // The timer stays the fallback: the ordinary retry still reconnects.
    await vi.advanceTimersByTimeAsync(1000);
    expect(FakeWebSocket.instances).toHaveLength(2);
  });
});

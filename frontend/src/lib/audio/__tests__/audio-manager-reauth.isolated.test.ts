/**
 * MOR-5728: the audio channel's keyed-refusal recovery — the audio manager
 * owns its own /api/v1/audio socket, so the policy lives here (mirroring the
 * WsChannel one): a keyed attach refused before open (the station's HTTP 403
 * reaches page script only as an anonymous 1006) re-claims the session ONCE
 * through the binding's `reacquire` (the control channel's own claim path)
 * and retries ONCE with the FRESH key after the fresh session's primary is
 * attached. Only the failed retry (or a refused re-claim) is reported, once
 * per episode. A keyless first attempt (page load before the key exists)
 * stays silent.
 */
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import type { RxAudioFocus, RxPlaybackDiagnostics, RxPlayer } from '../rx-player';
import type { TxCaptureFailure } from '../tx-mic';
import type { AudioControllerBinding } from '../audio-manager';

// Hoisted: the audio-manager import instantiates RxPlayer/TxMic at module load.
const { rxStart, rxStop, rxFlush } = vi.hoisted(() => ({
  rxStart: vi.fn(),
  rxStop: vi.fn(),
  rxFlush: vi.fn(),
}));

const playback: RxPlaybackDiagnostics = {
  schemaVersion: 1, contextState: 'running', sampleRate: 48000, receivedFrames: 0,
  validFrames: 0, decodedFrames: 0, pcmPeak: null, scheduledFrames: 0, suspendedDrops: 0,
  resumeOutcome: 'resolved', lastResumeError: null,
};

type ConsumedRxPlayer = Pick<RxPlayer,
  'start' | 'stop' | 'flush' | 'setJitterBounds' | 'stats' | 'diagnosticSnapshot'
  | 'setFocus' | 'setSplitStereo' | 'setChannelGainDb'
  | 'focus' | 'splitStereo' | 'mainGainDb' | 'subGainDb' | 'volume'>;

vi.mock('../rx-player', () => ({
  RxPlayer: class implements ConsumedRxPlayer {
    start = rxStart;
    stop = rxStop;
    flush = rxFlush;
    setJitterBounds = vi.fn();
    stats = vi.fn((): ReturnType<RxPlayer['stats']> => ({
      underruns: 0, bufferDepthMs: 0, droppedFrames: 2, playback,
    }));
    diagnosticSnapshot = vi.fn(() => null);
    setFocus = vi.fn();
    setSplitStereo = vi.fn();
    setChannelGainDb = vi.fn();
    get focus(): RxAudioFocus { return 'main'; }
    get splitStereo() { return false; }
    get mainGainDb() { return 0; }
    get subGainDb() { return 0; }
    get volume() { return 1; }
    set volume(_value: number) {}
  },
}));

vi.mock('../tx-mic', () => ({
  TxMic: class {
    start = vi.fn().mockResolvedValue(null);
    stop = vi.fn();
    applyServerCodec = vi.fn(() => ({ switched: false, error: null }));
    get active() { return true; }
    get lastCaptureFailureCategory() { return null; }
    get captureEpoch() { return 0; }
    static supported() { return true; }
    constructor(
      _send: (data: ArrayBuffer) => void,
      _onCaptureDied?: (failure: TxCaptureFailure) => void,
    ) {}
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
  protocol: string;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  onclose: ((event: { code: number; reason: string; wasClean: boolean }) => void) | null = null;

  constructor(public url: string, protocols: string | string[] = []) {
    const list = Array.isArray(protocols) ? protocols : [protocols];
    this.protocol = list[0] ?? '';
    FakeWebSocket.instances.push(this);
  }

  send(data: string) {
    this.sent.push(data);
  }

  close() {
    this.readyState = 3;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  /** The server dropping (or refusing) the socket: what a browser reports
   *  for an HTTP 403 handshake refusal is the anonymous 1006 pre-open close. */
  serverClose(code = 1006, reason = '') {
    this.readyState = 3;
    this.onclose?.({ code, reason, wasClean: false });
  }
}

const KEY1 = 'a'.repeat(64);
const KEY2 = 'b'.repeat(64);
const token = (key: string) => `rigplane-controller-v1.${key}`;

interface BindingState {
  key: string | null;
  epoch: number;
}

function makeBinding(state: BindingState = { key: KEY1, epoch: 7 }) {
  const binding: AudioControllerBinding & {
    reacquire: Mock<() => Promise<void>>;
    waitForPrimary: Mock<() => Promise<void>>;
  } = {
    remote: () => false,
    ready: () => true,
    epoch: () => state.epoch,
    current: (epoch) => epoch === state.epoch,
    protocols: () => (state.key === null ? [] : [token(state.key)]),
    role: () => 'primary',
    reacquire: vi.fn(async () => {
      state.key = KEY2;
      state.epoch += 1;
    }),
    waitForPrimary: vi.fn(async () => {}),
  };
  return binding;
}

describe('audio keyed-refusal re-auth (MOR-5728)', () => {
  beforeEach(() => {
    vi.resetModules(); vi.clearAllMocks(); vi.useFakeTimers();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
  });
  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.unstubAllEnvs(); vi.unstubAllGlobals(); vi.useRealTimers();
  });

  async function rig(state?: BindingState) {
    const { audioManager } = await import('../audio-manager');
    const notify = vi.fn();
    audioManager.setOperatorNotifier(notify);
    const binding = makeBinding(state);
    audioManager.setControllerBinding(binding);
    audioManager.startRx();
    return { audioManager, notify, binding };
  }

  const flush = () => vi.advanceTimersByTimeAsync(0);

  it('re-claims once after a keyed refusal and retries with the fresh key; success resumes audio silently', async () => {
    const { notify, binding } = await rig();
    const first = FakeWebSocket.instances[0];
    expect(first.protocol).toBe(token(KEY1));
    first.open();
    // Mid-session drop: the ordinary reconnect takes the CURRENT key.
    first.serverClose();
    await vi.advanceTimersByTimeAsync(600);   // backoff floor is 500 ms
    const retried = FakeWebSocket.instances.at(-1)!;
    expect(retried).not.toBe(first);
    expect(retried.protocol).toBe(token(KEY1));
    // The station refuses that stale key at the upgrade (anonymous 1006).
    retried.serverClose();
    await flush(); await flush();
    expect(binding.reacquire).toHaveBeenCalledTimes(1);
    expect(binding.waitForPrimary).toHaveBeenCalledTimes(1);
    // The one retry carries the FRESH key, never the refused one.
    const fresh = FakeWebSocket.instances.at(-1)!;
    expect(fresh).not.toBe(retried);
    expect(fresh.protocol).toBe(token(KEY2));
    fresh.open();
    await flush();
    expect(notify).not.toHaveBeenCalled();
    expect(fresh.sent.some((raw) => JSON.parse(raw).type === 'audio_start')).toBe(true);
  });

  it('403 then 403: the failed retry is reported once with no reason given, and never re-claims again', async () => {
    const { notify, binding } = await rig();
    FakeWebSocket.instances[0].open();
    FakeWebSocket.instances[0].serverClose();
    await vi.advanceTimersByTimeAsync(600);
    FakeWebSocket.instances.at(-1)!.serverClose();   // first keyed refusal
    await flush(); await flush();
    const fresh = FakeWebSocket.instances.at(-1)!;
    expect(fresh.protocol).toBe(token(KEY2));
    fresh.serverClose();                             // the one retry also refused
    await flush();
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error',
      'Audio was refused by the station: no reason given. Reconnect.',
      'audioRefusedNoReason',
    );
    // The ordinary backoff keeps trying, quietly, without another re-claim.
    await vi.advanceTimersByTimeAsync(1200);
    const again = FakeWebSocket.instances.at(-1)!;
    expect(again).not.toBe(fresh);
    again.serverClose();
    await flush();
    expect(binding.reacquire).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledTimes(1);
  });

  it('a refused re-claim reports the station\'s closed refusal code and runs no retry', async () => {
    const { notify, binding } = await rig();
    binding.reacquire.mockRejectedValue(Object.assign(new Error('refused'), { code: 'controller_busy' }));
    FakeWebSocket.instances[0].open();
    FakeWebSocket.instances[0].serverClose();
    await vi.advanceTimersByTimeAsync(600);
    const retried = FakeWebSocket.instances.at(-1)!;
    retried.serverClose();                           // first keyed refusal
    await flush(); await flush();
    expect(binding.reacquire).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error',
      'Audio was refused by the station: controller_busy. Reconnect.',
      'audioRefusedByStation',
      { reason: 'controller_busy' },
    );
    // The retry never ran: the failed re-claim produced no new socket.
    expect(FakeWebSocket.instances.at(-1)).toBe(retried);
  });

  it('the first connect before the key exists stays silent and claims nothing', async () => {
    const { notify, binding } = await rig({ key: null, epoch: 0 });
    const first = FakeWebSocket.instances[0];
    expect(first.protocol).toBe('');                 // keyless
    first.serverClose();                             // refused before any key existed
    await flush();
    expect(notify).not.toHaveBeenCalled();
    expect(binding.reacquire).not.toHaveBeenCalled();
  });

  it('a new RX demand after a reported refusal starts the episode over', async () => {
    const { audioManager, notify, binding } = await rig();
    FakeWebSocket.instances[0].open();
    FakeWebSocket.instances[0].serverClose();
    await vi.advanceTimersByTimeAsync(600);
    FakeWebSocket.instances.at(-1)!.serverClose();   // first keyed refusal
    await flush(); await flush();
    const fresh = FakeWebSocket.instances.at(-1)!;
    fresh.serverClose();                             // retry refused: reported
    await flush();
    expect(notify).toHaveBeenCalledTimes(1);
    // The operator's reconnect action: stop, start — a fresh episode.
    audioManager.stopRx();
    audioManager.startRx();
    await vi.advanceTimersByTimeAsync(0);
    const demandSocket = FakeWebSocket.instances.at(-1)!;
    demandSocket.serverClose();                      // keyed refusal again
    await flush(); await flush();
    expect(binding.reacquire).toHaveBeenCalledTimes(2);
    expect(notify).toHaveBeenCalledTimes(1);         // still no message: re-auth first
  });
});

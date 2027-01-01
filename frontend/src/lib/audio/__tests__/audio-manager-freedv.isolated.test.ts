import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { RxAudioFocus, RxPlaybackDiagnostics, RxPlayer } from '../rx-player';

// File-scoped producer-shaped doubles, mirroring
// `audio-manager.isolated.test.ts`: the manager under test is imported fresh
// per test (vi.resetModules), so these are the only collaborators it sees.
const rxStart = vi.fn();
const rxStop = vi.fn();
const rxFlush = vi.fn();
const rxFed = vi.fn();
const rxSetJitterBounds = vi.fn();
const rxConstruct = vi.fn();
const playback: RxPlaybackDiagnostics = {
  schemaVersion: 1, contextState: 'suspended', sampleRate: 48000,
  receivedFrames: 2, validFrames: 2, decodedFrames: 0, pcmPeak: null,
  scheduledFrames: 0, suspendedDrops: 2, resumeOutcome: 'resolved', lastResumeError: null,
};
const rxStats = vi.fn((): ReturnType<RxPlayer['stats']> => ({
  underruns: 0, bufferDepthMs: 0, droppedFrames: 0, playback,
}));
const txStart = vi.fn().mockResolvedValue(null);
const txStop = vi.fn();
const txApplyServerCodec = vi.fn(() => ({ switched: false, error: null }));

// The members AudioManager consumes, taken from the producer's own class so a
// changed RxPlayer member fails type checking here (review round 1).
type ConsumedRxPlayer = Pick<RxPlayer,
  'start' | 'stop' | 'flush' | 'feed' | 'setJitterBounds' | 'stats'
  | 'setFocus' | 'setSplitStereo' | 'setChannelGainDb'
  | 'focus' | 'splitStereo' | 'mainGainDb' | 'subGainDb' | 'volume'>;

vi.mock('../rx-player', () => ({
  RxPlayer: class implements ConsumedRxPlayer {
    constructor(enabled: boolean) { rxConstruct(enabled); }
    start = rxStart;
    stop = rxStop;
    flush = rxFlush;
    feed = rxFed;
    setJitterBounds = rxSetJitterBounds;
    stats = rxStats;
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
    start = txStart;
    stop = txStop;
    applyServerCodec = txApplyServerCodec;
    get active() { return true; }
    get lastCaptureFailureCategory(): string | null { return null; }
    static supported() { return true; }
    constructor() {}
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
  setRxAttemptFailed: vi.fn(),
  setTxError: vi.fn(),
}));

class FakeWebSocket {
  static OPEN = 1;
  static instances: FakeWebSocket[] = [];
  readyState = 0;
  sent: unknown[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: ((event: { code: number; reason: string }) => void) | null = null;
  constructor(public url: string) {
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
}

function rxStarts(sent: unknown[]): Record<string, unknown>[] {
  return sent
    .map((message) => JSON.parse(String(message)) as Record<string, unknown>)
    .filter((message) => message.type === 'audio_start' && message.direction === 'rx');
}

describe('AudioManager digital voice flag (MOR-3139)', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.clearAllMocks();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
  });

  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.unstubAllGlobals();
  });

  async function rxWithOpenSocket() {
    const { audioManager } = await import('../audio-manager');
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    return { audioManager, ws };
  }

  it('omits rx_digital_voice while nobody wants speech', async () => {
    const { ws } = await rxWithOpenSocket();
    const starts = rxStarts(ws.sent);
    expect(starts.length).toBeGreaterThan(0);
    for (const start of starts) {
      expect(start).not.toHaveProperty('rx_digital_voice');
    }
  });

  it('sends rx_digital_voice: true once wanted, re-requesting RX at once', async () => {
    const { audioManager, ws } = await rxWithOpenSocket();
    expect(audioManager.getRxDigitalVoice()).toBe(false);
    ws.sent = [];
    audioManager.setRxDigitalVoice(true);
    expect(audioManager.getRxDigitalVoice()).toBe(true);
    const starts = rxStarts(ws.sent);
    expect(starts).toHaveLength(1);
    expect(starts[0]).toHaveProperty('rx_digital_voice', true);
  });

  it('"Hear radio" drops the flag with another audio_start and keeps RX up', async () => {
    const { audioManager, ws } = await rxWithOpenSocket();
    audioManager.setRxDigitalVoice(true);
    expect(audioManager.rxEnabled).toBe(true);
    ws.sent = [];
    // The panel's "Hear radio" toggle: this browser asks for the radio's
    // own sound again, the station keeps decoding.
    audioManager.setRxDigitalVoice(false);
    expect(audioManager.getRxDigitalVoice()).toBe(false);
    const starts = rxStarts(ws.sent);
    expect(starts).toHaveLength(1);
    expect(starts[0]).not.toHaveProperty('rx_digital_voice');
    expect(audioManager.rxEnabled).toBe(true);
    expect(ws.sent.map(String).some((message) => message.includes('audio_stop'))).toBe(false);
  });

  it('carries a flag set before the start on the first audio_start', async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.setRxDigitalVoice(true);
    // No socket yet: nothing is sent, the flag waits for the start.
    expect(FakeWebSocket.instances).toHaveLength(0);
    audioManager.startRx();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    const starts = rxStarts(ws.sent);
    expect(starts).toHaveLength(1);
    expect(starts[0]).toHaveProperty('rx_digital_voice', true);
  });

  it('ignores a repeated set to the same value', async () => {
    const { audioManager, ws } = await rxWithOpenSocket();
    ws.sent = [];
    audioManager.setRxDigitalVoice(false);
    expect(rxStarts(ws.sent)).toHaveLength(0);
  });
});

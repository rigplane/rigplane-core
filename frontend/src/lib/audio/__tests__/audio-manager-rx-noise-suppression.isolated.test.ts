/**
 * Listening-only RNNoise on the audio WebSocket (MOR-5469, slice 3).
 *
 * The messages here are the ones the real Core handler speaks
 * (`src/rigplane/web/handlers/audio.py`: `parse_rx_noise_suppression_request`
 * on `audio_start` / `audio_config`, and the `rx_noise_suppression`
 * acknowledgement `negotiated_rx_format` nests in `audio_format`).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { RX_NOISE_SUPPRESSION_KEY } from '../../stores/rx-noise-suppression.svelte';

vi.mock('../rx-player', () => ({
  RxPlayer: class {
    start = vi.fn();
    stop = vi.fn();
    flush = vi.fn();
    setJitterBounds = vi.fn();
    stats = vi.fn(() => ({ underruns: 0, bufferDepthMs: 0, droppedFrames: 0 }));
    feed = vi.fn();
    setFocus = vi.fn();
    setSplitStereo = vi.fn();
    setChannelGainDb = vi.fn();
    get focus() { return 'main'; }
    get splitStereo() { return false; }
    get mainGainDb() { return 0; }
    get subGainDb() { return 0; }
    set volume(_value: number) {}
  },
}));
vi.mock('../../stores/connection.svelte', () => ({ setAudioConnected: vi.fn() }));
vi.mock('../../stores/audio.svelte', () => ({
  setRxEnabled: vi.fn(), setTxEnabled: vi.fn(), setTxCodecFallback: vi.fn(),
  setRxError: vi.fn(), setTxError: vi.fn(),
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
  constructor(_url: string) { FakeWebSocket.instances.push(this); }
  send(data: unknown) { this.sent.push(data); }
  close() { this.readyState = 3; }
  open() { this.readyState = FakeWebSocket.OPEN; this.onopen?.(); }
  serverClose() { this.readyState = 3; this.onclose?.({ code: 1006, reason: 'rearm' }); }
  serverText(msg: unknown) { this.onmessage?.({ data: JSON.stringify(msg) }); }
  messages(): Record<string, unknown>[] {
    return this.sent.map((s) => JSON.parse(s as string) as Record<string, unknown>);
  }
}

/** A real `audio_format` frame: the producer's `AudioRxFormat` shape. */
const audioFormat = (rx_noise_suppression?: unknown) => ({
  type: 'audio_format', codec: 'pcm16', sample_rate: 48000, channels: 1, frame_ms: 20,
  ...(rx_noise_suppression === undefined ? {} : { rx_noise_suppression }),
});

async function openManager() {
  const { audioManager } = await import('../audio-manager');
  audioManager.startRx();
  const ws = FakeWebSocket.instances.at(-1)!;
  ws.open();
  return { audioManager, ws };
}

describe('listening-only RNNoise on the audio socket (MOR-5469)', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.useFakeTimers();
    localStorage.clear();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost:5173' });
  });
  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  // Kills: the field missing from audio_start (the station reads absent as off).
  it('asks for it off by default in audio_start', async () => {
    const { ws } = await openManager();
    const start = ws.messages().find((m) => m.type === 'audio_start' && m.direction === 'rx')!;
    expect(start.rx_noise_suppression).toBe(false);
  });

  // Kills: a preference that is not persisted per origin or not restored.
  it('persists the preference and replays it in the next audio_start after a reload', async () => {
    const { audioManager, ws } = await openManager();
    audioManager.setRxNoiseSuppression(true);
    expect(localStorage.getItem(RX_NOISE_SUPPRESSION_KEY)).toBe('1');
    expect(ws.messages().at(-1)).toEqual({ type: 'audio_config', rx_noise_suppression: true });
    audioManager.destroy();

    vi.resetModules();
    FakeWebSocket.instances = [];
    const reloaded = await openManager();
    const start = reloaded.ws.messages().find((m) => m.type === 'audio_start')!;
    expect(start.rx_noise_suppression).toBe(true);
  });

  // Kills: a reconnect that silently drops the listening stage.
  it('replays the preference when the socket reconnects', async () => {
    const { audioManager, ws } = await openManager();
    audioManager.setRxNoiseSuppression(true);
    ws.serverClose();
    await vi.advanceTimersByTimeAsync(5_000);
    const next = FakeWebSocket.instances.at(-1)!;
    expect(next).not.toBe(ws);
    next.open();
    expect(next.messages().find((m) => m.type === 'audio_start')!.rx_noise_suppression).toBe(true);
  });

  // Kills: a routing audio_config that omits the field and so turns it off.
  it('carries the preference in the routing audio_config too', async () => {
    const caps = await import('$lib/stores/capabilities.svelte');
    vi.spyOn(caps, 'getCapabilities').mockReturnValue({
      capabilities: ['lan_dual_rx_audio_routing'],
    } as unknown as ReturnType<typeof caps.getCapabilities>);
    const { audioManager, ws } = await openManager();
    audioManager.setRxNoiseSuppression(true);
    ws.sent = [];
    audioManager.setAudioConfig({ focus: 'sub' });
    const cfg = ws.messages().find((m) => m.type === 'audio_config')!;
    expect(cfg).toHaveProperty('focus');
    expect(cfg.rx_noise_suppression).toBe(true);
  });

  // Kills: showing the request as the state.
  it('is unconfirmed until the station acknowledges, whatever was requested', async () => {
    const { audioManager } = await openManager();
    audioManager.setRxNoiseSuppression(true);
    expect(audioManager.rxNoiseSuppression).toBeNull();
  });

  it('reports exactly the confirmation the station sends in audio_format', async () => {
    const { audioManager, ws } = await openManager();
    ws.serverText(audioFormat({ supported: true, applied: true, error: null }));
    expect(audioManager.rxNoiseSuppression).toEqual({ supported: true, applied: true, error: null });
    ws.serverText(audioFormat({ supported: true, applied: false, error: 'provider_error' }));
    expect(audioManager.rxNoiseSuppression)
      .toEqual({ supported: true, applied: false, error: 'provider_error' });
    ws.serverText(audioFormat({ supported: false, applied: false, error: 'unavailable' }));
    expect(audioManager.rxNoiseSuppression)
      .toEqual({ supported: false, applied: false, error: 'unavailable' });
  });

  // Kills: an old server (no field) or a malformed one reading as enabled.
  it.each([
    ['absent (old server)', undefined],
    ['wrong types', { supported: 'yes', applied: true, error: null }],
    ['unknown error value', { supported: true, applied: true, error: 'weird' }],
    ['not an object', true],
  ])('treats %s as unconfirmed', async (_name, payload) => {
    const { audioManager, ws } = await openManager();
    ws.serverText(audioFormat({ supported: true, applied: true, error: null }));
    ws.serverText(audioFormat(payload));
    expect(audioManager.rxNoiseSuppression).toBeNull();
  });

  // Kills: a stale confirmation outliving its socket or stream.
  it('forgets the confirmation when the link drops or RX stops', async () => {
    const { audioManager, ws } = await openManager();
    ws.serverText(audioFormat({ supported: true, applied: true, error: null }));
    ws.serverClose();
    expect(audioManager.rxNoiseSuppression).toBeNull();

    await vi.advanceTimersByTimeAsync(5_000);
    const next = FakeWebSocket.instances.at(-1)!;
    next.open();
    next.serverText(audioFormat({ supported: true, applied: true, error: null }));
    audioManager.stopRx();
    expect(audioManager.rxNoiseSuppression).toBeNull();
  });

  // Kills: clients sharing a preference (each origin owns its own).
  it('keeps the preference per origin store, not on the socket', async () => {
    const { audioManager } = await openManager();
    audioManager.setRxNoiseSuppression(true);
    localStorage.clear();
    vi.resetModules();
    const store = await import('../../stores/rx-noise-suppression.svelte');
    store.reloadRxNoiseSuppressionForTests();
    expect(store.getRxNoiseSuppressionRequested()).toBe(false);
  });
});

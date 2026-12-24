/**
 * MOR-6408: while a transmit start of this page waits, the page says for what.
 *
 * The real chain: ManagedTxController → tx-adapter → AudioManager → the wait
 * store → Toast.svelte. Only the microphone, the player, the socket and the
 * clock are fakes.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { setLocale } from '$lib/i18n';
import type { TxCaptureFailure } from '$lib/audio/tx-mic';
import type { AudioControllerBinding } from '$lib/audio/audio-manager';

const h = vi.hoisted(() => ({
  /** True: the wait never reaches the page — the "without the text" run. */
  muted: false,
  micStart: null as unknown as () => Promise<unknown>,
  micGeneration: 0,
}));

vi.mock('$lib/stores/tx-wait.svelte', async (importOriginal) => {
  const real = await importOriginal<typeof import('$lib/stores/tx-wait.svelte')>();
  return {
    ...real,
    setTxWait: (next: Parameters<typeof real.setTxWait>[0]) => { if (!h.muted) real.setTxWait(next); },
  };
});

vi.mock('$lib/audio/rx-player', () => ({
  RxPlayer: class {
    start = vi.fn();
    stop = vi.fn();
    flush = vi.fn();
    feed = vi.fn();
    setJitterBounds = vi.fn();
    stats = () => ({ underruns: 0, bufferDepthMs: 0, droppedFrames: 0 });
    diagnosticSnapshot = () => null;
    setFocus = vi.fn();
    setSplitStereo = vi.fn();
    setChannelGainDb = vi.fn();
    focus = 'main';
    splitStereo = false;
    mainGainDb = 0;
    subGainDb = 0;
    volume = 1;
  },
}));

vi.mock('$lib/audio/tx-mic', () => ({
  TxMic: class {
    start = () => h.micStart();
    stop = () => { h.micGeneration += 1; };
    applyServerCodec = () => ({ switched: false, error: null });
    active = true;
    inputFacts = null;
    lastCaptureFailureCategory = null;
    get captureEpoch() { return h.micGeneration; }
    static supported() { return true; }
  },
}));

vi.mock('$lib/transport/ws-client', () => ({ onMessage: () => () => {} }));
vi.mock('$lib/runtime/adapters/mod-input-tx-guard.svelte', () => ({ armModInputTxGuard: vi.fn() }));
vi.mock('$lib/runtime/adapters/mod-input-auto.svelte', () => ({
  autoSetLanModInputForTx: vi.fn(), restoreModInputAfterTx: vi.fn(),
}));
vi.mock('$lib/runtime/frontend-runtime', async () => {
  const { audioManager } = await import('$lib/audio/audio-manager');
  return {
    runtime: {
      startTx: () => audioManager.startTx(),
      stopTx: (options?: { automatic?: boolean }) => audioManager.stopTx(options),
      noteTxStartPending: () => { void audioManager.noteTxStartPending(); },
      onTxAudioDied: (callback: () => void) => audioManager.onTxAudioDied(callback),
    },
  };
});

import Toast from '../Toast.svelte';
import { audioManager } from '$lib/audio/audio-manager';
import { getTxAudioControl } from '$lib/runtime/adapters/tx-adapter';
import { ManagedTxController } from '$lib/runtime/tx-controller/managed-controller';

class FakeWebSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  static last: FakeWebSocket | null = null;
  readyState = FakeWebSocket.CONNECTING;
  binaryType = '';
  protocol = '';
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  onclose: ((event: { code: number; reason: string }) => void) | null = null;
  constructor() { FakeWebSocket.last = this; }
  send() {}
  close() { this.readyState = 3; }
  open() { this.readyState = FakeWebSocket.OPEN; this.onopen?.(); }
  text(message: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(message) }); }
}

const soundReady = { type: 'audio_tx_format', codec: 'opus', opus_decode: true, sample_rate: 48000 };
// The server's AudioTxOpenTimeout (src/rigplane/web/handlers/audio.py),
// pinned there by tests/test_mor6408_tx_open_timeout.py.
const soundTimedOut = {
  type: 'error', message: 'audio_start: TX audio did not open in time', direction: 'tx', reason: 'open_timeout',
};
const binding = (remote: boolean): AudioControllerBinding => ({
  remote: () => remote, ready: () => true, epoch: () => 1, current: () => true, protocols: () => [],
  role: () => 'primary',
});

let host: HTMLDivElement;
let app: ReturnType<typeof mount>;
let controller: ManagedTxController;
let commands: Array<{ at: number; op: string }>;
const notify = vi.fn();
const permissionQuery = vi.fn();

const waitText = (): string | null => {
  flushSync();
  return host.querySelector('[data-testid="tx-audio-wait"] .toast-msg')?.textContent?.trim() ?? null;
};
const pass = (ms: number) => vi.advanceTimersByTimeAsync(ms);

const SOUND = 'Waiting for the transmit sound…';
const PERMISSION = 'Waiting for permission to use the microphone. Allow it in the window that asks, then you can transmit.';

/** A microphone that answers only when told. */
function pendingMic(): (failure: TxCaptureFailure | null) => void {
  let settle!: (failure: TxCaptureFailure | null) => void;
  h.micStart = () => new Promise((resolve) => { settle = resolve; });
  return (failure) => settle(failure);
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('WebSocket', FakeWebSocket);
  for (const level of ['log', 'warn', 'error'] as const) vi.spyOn(console, level).mockImplementation(() => {});
  h.muted = false;
  h.micStart = async () => null;
  FakeWebSocket.last = null;
  notify.mockClear();
  permissionQuery.mockReset().mockResolvedValue({ state: 'prompt' });
  Object.defineProperty(navigator, 'permissions', { configurable: true, value: { query: permissionQuery } });
  localStorage.clear();
  setLocale('en-US');
  audioManager.setOperatorNotifier(notify);
  audioManager.setControllerBinding(binding(true));
  host = document.createElement('div');
  document.body.appendChild(host);
  app = mount(Toast, { target: host });

  commands = [];
  const zero = Date.now();
  // The station holds what the page's commands made of it.
  let intent: 'momentary' | 'latched' | null = null;
  const record = async (op: string) => {
    commands.push({ at: Date.now() - zero, op });
    intent = op === 'ptt_on' ? 'momentary' : op === 'transmit_on' ? 'latched' : null;
    return 'accepted' as const;
  };
  const audio = getTxAudioControl();
  controller = new ManagedTxController({
    snapshot: () => ({
      phase: intent ? 'active' : 'idle', intent, radioTx: intent ? 'on' : 'off',
      txRisk: intent ? 'confirmed-on' : 'none', fault: null, faultDetail: null, fresh: true,
      releaseRequired: false, configuredSeconds: 180, remainingMs: null, lastOperation: null,
    }),
    refresh: async () => {},
    invalidate: () => {},
    sendPtt: record,
    submit: record,
    setTot: async () => {},
    startAudio: audio.startManagedTx,
    stopLocalAudio: audio.stopLocalAudio,
    onAudioDied: audio.onTxAudioDied,
  });
});

afterEach(async () => {
  await controller.pttOff();
  controller.dispose();
  await pass(0);
  unmount(app);
  host.remove();
  audioManager.destroy();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  Reflect.deleteProperty(navigator, 'permissions');
});

describe('a transmit start that waits says for what (MOR-6408)', () => {
  it('names the transmit sound after a second, and is gone when the sound is ready', async () => {
    controller.pttOn();
    await pass(0);
    FakeWebSocket.last!.open();
    await pass(990);
    expect(waitText()).toBeNull();
    await pass(20);
    expect(waitText()).toBe(SOUND);

    FakeWebSocket.last!.text(soundReady);
    expect(waitText()).toBeNull();
    await pass(5_000);
    expect(waitText()).toBeNull();
    expect(commands.map(({ op }) => op)).toEqual(['ptt_on']);
  });

  it('shows nothing on a quick start', async () => {
    controller.pttOn();
    await pass(0);
    FakeWebSocket.last!.open();
    await pass(300);
    expect(waitText()).toBeNull();
    FakeWebSocket.last!.text(soundReady);
    for (let i = 0; i < 20; i += 1) {
      await pass(250);
      expect(waitText()).toBeNull();
    }
  });

  it('is gone the moment the operator lets go', async () => {
    controller.pttOn();
    await pass(1_500);
    expect(waitText()).toBe(SOUND);
    void controller.pttOff();
    expect(waitText()).toBeNull();
    await pass(5_000);
    expect(waitText()).toBeNull();
  });

  it('is gone when the sound did not open, and the notice names that cause', async () => {
    controller.pttOn();
    await pass(0);
    FakeWebSocket.last!.open();
    await pass(8_000);
    expect(waitText()).toBe(SOUND);
    FakeWebSocket.last!.text(soundTimedOut);
    expect(waitText()).toBeNull();
    expect(notify).toHaveBeenCalledExactlyOnceWith(
      'error', expect.stringContaining('transmit sound did not open'), 'txAudioOpenTimeout',
    );
    expect(audioManager.txEnabled).toBe(false);
    await pass(5_000);
    expect(commands.map(({ op }) => op)).not.toContain('ptt_on');
  });

  it('names the microphone permission while the browser asks, then the sound', async () => {
    const answer = pendingMic();
    controller.pttOn();
    await pass(1_010);
    expect(waitText()).toBe(PERMISSION);
    answer(null);
    await pass(0);
    expect(waitText()).toBe(SOUND);
    FakeWebSocket.last!.open();
    FakeWebSocket.last!.text(soundReady);
    expect(waitText()).toBeNull();
  });

  it('is gone when the permission is refused', async () => {
    const answer = pendingMic();
    controller.pttOn();
    await pass(1_010);
    expect(waitText()).toBe(PERMISSION);
    answer({ code: 'permission', category: 'NotAllowedError', reason: 'permission denied', at: 0 });
    await pass(0);
    expect(waitText()).toBeNull();
    expect(notify).toHaveBeenCalledWith('error', expect.any(String), 'txAudioMicPermissionDenied', expect.anything());
  });

  it('does not talk about permission when it is already granted', async () => {
    permissionQuery.mockResolvedValue({ state: 'granted' });
    const answer = pendingMic();
    controller.pttOn();
    await pass(1_010);
    expect(waitText()).toBe(SOUND);
    void controller.pttOff();
    answer(null);
  });

  it('an engine that cannot tell the permission still says a microphone request is open', async () => {
    permissionQuery.mockRejectedValue(new TypeError('unsupported'));
    const answer = pendingMic();
    controller.pttOn();
    await pass(1_010);
    expect(waitText()).toBe(PERMISSION);
    void controller.pttOff();
    answer(null);
  });

  it('a second press behind an unanswered permission request says why it does nothing', async () => {
    const answer = pendingMic();
    controller.pttOn();
    await pass(400);
    void controller.pttOff();
    await pass(2_000);
    expect(notify).not.toHaveBeenCalled();
    controller.pttOn();
    await pass(0);
    expect(notify).toHaveBeenCalledExactlyOnceWith('warning', PERMISSION, 'txAudioWaitingPermission');
    void controller.pttOff();
    answer(null);
  });

  it('local control: the cause is named, the transmission is not touched', async () => {
    audioManager.setControllerBinding(binding(false));
    controller.pttOn();
    await pass(0);
    FakeWebSocket.last!.open();
    expect(commands.map(({ op }) => op)).toEqual(['ptt_on']);
    await pass(8_000);
    expect(waitText()).toBe(SOUND);
    FakeWebSocket.last!.text(soundTimedOut);
    expect(waitText()).toBeNull();
    expect(notify).toHaveBeenCalledExactlyOnceWith('error', expect.any(String), 'txAudioOpenTimeout');
    await pass(3_000);
    expect(audioManager.txEnabled).toBe(true);
    expect(commands.map(({ op }) => op)).toEqual(['ptt_on']);
  });

  it('is no button and stands last in the stack', async () => {
    controller.pttOn();
    await pass(1_010);
    expect(waitText()).toBe(SOUND);
    const line = host.querySelector<HTMLElement>('[data-testid="tx-audio-wait"]')!;
    expect(line.tagName).toBe('DIV');
    expect(line.parentElement!.lastElementChild).toBe(line);
  });

  it.each([
    ['ru-RU', 'Ждём, когда включится звук для передачи…'],
    ['ja-JP', '送信用の音声の準備を待っています…'],
  ] as const)('speaks %s', async (locale, text) => {
    setLocale(locale);
    controller.pttOn();
    await pass(1_010);
    expect(waitText()).toBe(text);
  });

  it('sends the same commands at the same times with and without the text', async () => {
    async function script(muted: boolean) {
      h.muted = muted;
      commands.length = 0;
      const start = Date.now();
      let seen = false;
      // Sound ready after 5 s, held for 2 s, released.
      controller.pttOn();
      await pass(0);
      FakeWebSocket.last!.open();
      await pass(5_000);
      seen ||= waitText() !== null;
      FakeWebSocket.last!.text(soundReady);
      await pass(2_000);
      void controller.pttOff();
      await pass(1_000);
      // Released while still waiting: no key at all.
      controller.pttOn();
      await pass(3_000);
      seen ||= waitText() !== null;
      void controller.pttOff();
      await pass(1_000);
      // A latch that waits, then UNKEY.
      controller.pttOn();
      controller.transmitOn();
      await pass(2_000);
      FakeWebSocket.last!.open();
      FakeWebSocket.last!.text(soundReady);
      await pass(500);
      void controller.forceOff();
      await pass(3_000);
      return { seen, log: commands.map(({ at, op }) => ({ at: at - (start - zeroOf()), op })) };
    }
    const zero = Date.now();
    const zeroOf = () => zero;
    const shown = await script(false);
    const silent = await script(true);
    expect([shown.seen, silent.seen]).toEqual([true, false]);
    expect(silent.log).toEqual(shown.log);
    expect(shown.log).toEqual([
      { at: 5_000, op: 'ptt_on' },
      { at: 7_000, op: 'ptt_off' },
      { at: 14_000, op: 'transmit_on' },
      { at: 14_500, op: 'force_off' },
    ]);
  });
});

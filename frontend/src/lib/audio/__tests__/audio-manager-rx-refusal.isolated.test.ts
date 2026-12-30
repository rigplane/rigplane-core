import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import Toast from '../../../components/shared/Toast.svelte';
import type { ControllerRole, TransportCloseHandler } from '../../transport/message-transport';
import { setLocale } from '$lib/i18n';
import { _resetLocale } from '$lib/i18n/store.svelte';
import { validateCapabilities } from '$lib/types/capabilities';
import stateWireGoldens from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';
import type { RxPlayer } from '../rx-player';
import type { TxCaptureFailure } from '../tx-mic';
import type { AudioControllerBinding } from '../audio-manager';
type ConsumedRouting = Pick<RxPlayer, 'focus' | 'splitStereo' | 'setFocus' | 'setSplitStereo'>;

const txFailure = (code: TxCaptureFailure['code'], category: string, reason: string): TxCaptureFailure => ({
  code, category, reason, at: Date.now(),
});
// The rendered-toast describe runs the refusal through the REAL runtime
// notification path. These imports are static on purpose: Toast, the i18n
// runtime, the real ws-client bus, the audio manager singleton and the
// frontend-runtime module (whose singleton constructor installs the
// production operator-notifier binding) must all live in ONE module-registry
// generation. The other describes re-import the audio manager per test
// after `vi.resetModules()`; this file's static graph is unaffected by that.
import { audioManager as runtimeBoundAudioManager } from '../audio-manager';
import '$lib/runtime/frontend-runtime';

// Same jsdom Web Animations stub as Toast.component.test.ts /
// Toast.link-loss.component.test.ts: Svelte's `fly` transition needs
// `element.animate(...)` with an `onfinish` completion.
if (typeof (Element.prototype as any).animate !== 'function') {
  (Element.prototype as any).animate = function animate(
    _keyframes: unknown,
    options?: number | { duration?: number },
  ): Animation {
    const duration = typeof options === 'number' ? options : (options?.duration ?? 0);
    const fake = {
      playState: 'running' as AnimationPlayState,
      currentTime: 0,
      onfinish: null as (() => void) | null,
      oncancel: null,
      cancel() {
        fake.playState = 'idle';
      },
      finish() {
        fake.playState = 'finished';
        fake.onfinish?.();
      },
      addEventListener() {},
      removeEventListener() {},
    };
    setTimeout(() => {
      if (fake.playState === 'running') {
        fake.playState = 'finished';
        fake.onfinish?.();
      }
    }, duration);
    return fake as unknown as Animation;
  };
}

// Hoisted: the static audio-manager import above instantiates the mocked
// RxPlayer/TxMic at module load, before any file-scope const would run.
const { rxStart, rxStop, txStart, txStop } = vi.hoisted(() => ({
  rxStart: vi.fn(),
  rxStop: vi.fn(),
  txStart: vi.fn().mockResolvedValue(null),
  txStop: vi.fn(),
}));

vi.mock('../rx-player', () => ({
  RxPlayer: class implements ConsumedRouting {
    start = rxStart;
    stop = rxStop;
    flush = vi.fn();
    setJitterBounds = vi.fn();
    diagnosticSnapshot = vi.fn(() => null);
    stats = vi.fn(() => ({
      underruns: 0,
      bufferDepthMs: 0,
      droppedFrames: 0,
    }));
    focus: ConsumedRouting['focus'] = 'main';
    splitStereo: ConsumedRouting['splitStereo'] = false;
    setFocus(value: Parameters<ConsumedRouting['setFocus']>[0]) { this.focus = value; }
    setSplitStereo(value: Parameters<ConsumedRouting['setSplitStereo']>[0]) { this.splitStereo = value; }
    setChannelGainDb = vi.fn();
    get mainGainDb() { return 0; }
    get subGainDb() { return 0; }
    set volume(_value: number) {}
  },
}));

vi.mock('../tx-mic', () => ({
  TxMic: class {
    start = txStart;
    stop = txStop;
    applyServerCodec = vi.fn(() => ({ switched: false, error: null }));
    get active() { return true; }
    get lastCaptureFailureCategory() { return null; }
    static supported() { return true; }
    constructor(
      _send: (data: ArrayBuffer) => void,
      _onCaptureDied?: (failure: TxCaptureFailure) => void,
    ) {}
  },
}));

// MOR-5389: an RX refusal with no advice of its own (`other`, an unknown
// category) reads the retained failure record through `GET /api/v1/info`.
// That read goes through the REST seam; no other refusal path calls it.
const infoFetch = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('$lib/api/api-fetch', () => ({ apiFetch: infoFetch }));

const INFO_UNAVAILABLE = { ok: false, status: 503, json: async () => ({}) } as unknown as Response;

/** Make `GET /api/v1/info` serve the retained `audioReceive` record. */
function serveInfoFailure(failure: unknown, status = 200): void {
  infoFetch.mockResolvedValue({
    ok: status < 400,
    status,
    json: async () => ({ audioReceive: { schemaVersion: 1, failure } }),
  } as Response);
}
/** The refusal frame of a category that has no holder and no candidates. */
const categoryRefusal = (reason: unknown) => ({
  type: 'error',
  message: `audio_start: RX audio failed to start: ${String(reason)}`,
  reason,
});
/** The record `rx_start_status` retains for an `other` failure. */
const otherRecord = (detailReason: unknown) => ({
  stage: 'rx_start', code: 'core_rx_start_failed', reason: 'other',
  detail: { reason: detailReason, candidates: null },
});

// Spread the real store modules so every consumer deeper in the import
// graph (Toast, frontend-runtime) finds its named exports; only the writes
// the audio manager performs are stubbed.
vi.mock('../../stores/connection.svelte', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../stores/connection.svelte')>(),
  setAudioConnected: vi.fn(),
}));

// The rendered-toast describe imports the REAL frontend-runtime module so
// the production operator-notifier binding is installed for real; the
// subsystems that are not on the refusal-toast path are stubbed to keep the
// import graph small.
vi.mock('$lib/runtime/system-controller', () => ({
  systemController: { connect: vi.fn(), disconnect: vi.fn(async () => {}) },
}));
vi.mock('$lib/runtime/scope-controller.svelte', () => ({
  scopeController: {
    hardwareScopeDriver: { start: vi.fn(), stop: vi.fn() },
    registerPresentationDriver: vi.fn(),
    subscribeHealth: vi.fn(() => () => {}),
    snapshotHealth: vi.fn(() => ({ demanded: false, transport: 'disconnected', frameSeen: false })),
  },
}));
vi.mock('$lib/runtime/commands/panel-commands', () => ({
  makeAudioRoutingHandlers: () => ({ restoreFromStorage: vi.fn() }),
}));
vi.mock('$lib/runtime/adapters/mod-input-auto.svelte', () => ({
  clearLegacyPendingModInputRestore: vi.fn(),
}));

class FakeWebSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  static instances: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  binaryType = '';
  protocol: string;
  sent: unknown[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  onclose: ((event: { code: number; reason: string }) => void) | null = null;

  constructor(public url: string, protocols: string | string[] = []) {
    const list = Array.isArray(protocols) ? protocols : [protocols];
    this.protocol = list[0] ?? '';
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

function serverText(socket: FakeWebSocket, message: Record<string, unknown>) {
  socket.onmessage?.({ data: JSON.stringify(message) });
}

describe('[new contract] AudioManager failure persistence and recovery (MOR-3753)', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.clearAllMocks();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost' });
    vi.useFakeTimers();
  });

  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('server RX refusal clears demand but latches rxError until an explicit stop', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    audioManager.startRx();
    expect(audioManager.rxEnabled).toBe(true);
    expect(audio.getAudioState().rxError).toBe(false);

    const socket = FakeWebSocket.instances[0];
    socket.open();

    // The server refuses the stream: demand ends (stopRx runs inside the
    // handler) but the failure must stay latched — demand alone would now
    // read "idle, all fine".
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device busy',
    });
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);

    // The no-op stop after a refusal is still an explicit stop: neutral.
    audioManager.stopRx();
    expect(audio.getAudioState().rxError).toBe(false);
  });

  it('a retried RX stream recovers cleanly; a second refusal re-latches', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    audioManager.startRx();
    const first = FakeWebSocket.instances[0];
    first.open();
    serverText(first, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device busy',
    });
    expect(audio.getAudioState().rxError).toBe(true);

    // A new attempt supersedes the latch and re-opens the socket.
    audioManager.startRx();
    expect(audio.getAudioState().rxError).toBe(false);
    expect(audioManager.rxEnabled).toBe(true);
    const second = FakeWebSocket.instances[1];
    expect(second).toBeDefined();
    second.open();
    expect(
      second.sent.some((raw) => {
        const msg = JSON.parse(raw as string);
        return msg.type === 'audio_start' && msg.direction === 'rx';
      }),
    ).toBe(true);

    // Accepted (no refusal): demand live, no error — successful recovery.
    expect(audioManager.rxEnabled).toBe(true);
    expect(audio.getAudioState().rxError).toBe(false);

    // A fresh refusal on the retry latches again.
    serverText(second, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device busy',
    });
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);
  });

  it('RX refusal keeps a concurrent TX stream alive', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    audioManager.startRx();
    expect(await audioManager.startTx()).toBeNull();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    expect(audioManager.txEnabled).toBe(true);

    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device busy',
    });
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);
    expect(audioManager.txEnabled).toBe(true);
  });

  it('server TX refusal clears demand but latches txError until an explicit stop', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    expect(await audioManager.startTx()).toBeNull();
    expect(audio.getAudioState().txError).toBe(false);
    const socket = FakeWebSocket.instances[0];
    socket.open();
    expect(audioManager.txEnabled).toBe(true);

    serverText(socket, { type: 'error', message: 'audio_start: TX audio unavailable' });
    expect(audioManager.txEnabled).toBe(false);
    expect(audio.getAudioState().txEnabled).toBe(false);
    expect(audio.getAudioState().txError).toBe(true);

    audioManager.stopTx();
    expect(audio.getAudioState().txError).toBe(false);
  });

  it('a genuine mic start failure latches txError without TX admission; an explicit stop acknowledges', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');
    const refused = txFailure('permission', 'NotAllowedError', 'permission denied');
    txStart.mockResolvedValueOnce(refused);

    await expect(audioManager.startTx()).resolves.toBe(refused.reason);

    expect(audioManager.txEnabled).toBe(false);
    expect(audio.getAudioState().txError).toBe(true);
    expect(FakeWebSocket.instances).toHaveLength(0);

    audioManager.stopTx();
    expect(audio.getAudioState().txError).toBe(false);
  });

  it('a retried capture clears the latched failure at entry, while the new capture is still pending', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');
    const refused = txFailure('permission', 'NotAllowedError', 'permission denied');
    txStart.mockResolvedValueOnce(refused);
    await expect(audioManager.startTx()).resolves.toBe(refused.reason);
    expect(audio.getAudioState().txError).toBe(true);

    const retried = txFailure('capture', 'NotFoundError', 'capture failed (NotFoundError)');
    let settleCapture!: (failure: TxCaptureFailure | null) => void;
    txStart.mockImplementationOnce(() => new Promise((resolve) => {
      settleCapture = resolve;
    }));
    const retry = audioManager.startTx();
    expect(audio.getAudioState().txError).toBe(false);
    expect(audioManager.txEnabled).toBe(false);

    settleCapture(retried);
    await expect(retry).resolves.toBe(retried.reason);
    expect(audio.getAudioState().txError).toBe(true);
    expect(audioManager.txEnabled).toBe(false);
    audioManager.stopTx();
  });

  it('operator cancellation of the capture start latches no failure', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');
    txStart.mockResolvedValueOnce(txFailure('cancelled', 'cancelled', 'capture start cancelled'));

    await expect(audioManager.startTx()).resolves.toBe('capture start cancelled');

    expect(audioManager.txEnabled).toBe(false);
    expect(audio.getAudioState().txError).toBe(false);
  });

  it('a thrown capture-setup failure latches the failed state and resolves through the failure path', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');
    const failure = new Error('AudioContext unavailable');
    txStart.mockRejectedValueOnce(failure);

    await expect(audioManager.startTx()).resolves.toBe('Error: AudioContext unavailable');

    expect(audioManager.txEnabled).toBe(false);
    expect(audio.getAudioState().txError).toBe(true);
    expect(FakeWebSocket.instances).toHaveLength(0);

    audioManager.stopTx();
    expect(audio.getAudioState().txError).toBe(false);
  });

  it('a socket that dies under RX demand latches rxError until the reconnect recovers', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    audioManager.startRx();
    const first = FakeWebSocket.instances[0];
    first.open();
    expect(audio.getAudioState().rxError).toBe(false);

    first.onclose?.({ code: 1006, reason: '' });
    expect(audioManager.rxEnabled).toBe(true);
    expect(audio.getAudioState().rxError).toBe(true);
    expect(audio.getAudioState().txError).toBe(false);

    vi.advanceTimersByTime(600);
    const second = FakeWebSocket.instances[1];
    second.open();
    expect(audio.getAudioState().rxError).toBe(false);
    expect(audioManager.rxEnabled).toBe(true);

    audioManager.stopRx();
    expect(audio.getAudioState().rxError).toBe(false);
  });

  it('a socket error under RX-only demand latches only rxError; an explicit stop clears it', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    audioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();

    socket.onerror?.({});
    expect(audio.getAudioState().rxError).toBe(true);
    expect(audio.getAudioState().txError).toBe(false);

    audioManager.stopRx();
    expect(audio.getAudioState().rxError).toBe(false);
  });

  it('a socket that dies under TX-only demand latches only txError and keeps TX for the resume', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    expect(await audioManager.startTx()).toBeNull();
    const socket = FakeWebSocket.instances[0];
    socket.open();

    socket.onclose?.({ code: 1006, reason: 'rearm' });
    expect(audioManager.txEnabled).toBe(true);
    expect(audio.getAudioState().txError).toBe(true);
    expect(audio.getAudioState().rxError).toBe(false);

    audioManager.stopTx();
    expect(audio.getAudioState().txError).toBe(false);
  });

  it('a server close with no browser demand latches nothing and reconnects nothing', async () => {
    const { audioManager } = await import('../audio-manager');
    const { setCapabilities } = await import('$lib/stores/capabilities.svelte');
    const wire = structuredClone(stateWireGoldens['IC-7610'].capabilities);
    expect(setCapabilities(validateCapabilities({
      ...wire, capabilities: [...wire.capabilities, 'lan_dual_rx_audio_routing'],
    }))).toBe(true);
    const audio = await import('../../stores/audio.svelte');

    audioManager.setAudioConfig({ focus: 'main', split_stereo: true });
    const socket = FakeWebSocket.instances[0];
    socket.open();
    expect(socket.sent).toContain(JSON.stringify({
      type: 'audio_config', focus: 'main', split_stereo: true, rx_noise_suppression: false,
    }));

    socket.onclose?.({ code: 1006, reason: 'rearm' });
    expect(audio.getAudioState().rxError).toBe(false);
    expect(audio.getAudioState().txError).toBe(false);
    vi.advanceTimersByTime(5000);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('automatic stopRx/destroy preserve the latched rxError and manufacture none; an explicit destroy acknowledges', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    audioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device busy',
    });
    expect(audio.getAudioState().rxError).toBe(true);
    expect(rxStop).toHaveBeenCalledTimes(1);

    // Automatic cleanup preserves the latch; idle audio manufactures none
    // and the media teardown does not re-run.
    audioManager.stopRx({ automatic: true });
    expect(audio.getAudioState().rxError).toBe(true);
    audioManager.destroy({ automatic: true });
    expect(audio.getAudioState().rxError).toBe(true);
    expect(audio.getAudioState().txError).toBe(false);
    expect(rxStop).toHaveBeenCalledTimes(1);

    // An explicit destroy acknowledges — still without media work.
    audioManager.destroy();
    expect(audio.getAudioState().rxError).toBe(false);
    expect(rxStop).toHaveBeenCalledTimes(1);
  });
});

// MOR-4030 case C. The exact wire frame the REAL `/api/v1/audio` WebSocket
// sends when another program holds the radio's codec (exclusive open and
// shared fallback both refused with `Invalid device [PaErrorCode -9996]`),
// asserted key for key by the Python twin
// tests/test_web_usb_pairing_integration.py
// ::test_w1_exclusive_preferred_in_use_refusal_reaches_ws_client
// [codec-held-by-another-program]. The same test asserts that an
// access-denied failure carries `reason: 'device_access_denied'` (P22).
const IN_USE_REFUSAL_FRAME = {
  type: 'error',
  message: 'audio_start: RX audio failed to start: device_in_use',
  reason: 'device_in_use',
};

// P22: the exact wire frame the backend emits when Windows refuses the
// open with E_ACCESSDENIED (see tests/test_audio_access_denied_p22.py).
const ACCESS_DENIED_REFUSAL_FRAME = {
  type: 'error',
  message: 'audio_start: RX audio failed to start: device_access_denied',
  reason: 'device_access_denied',
};

describe('RX refusal reason routing (MOR-3823)', () => {
  // The exact wire frame the backend emits for a pairing refusal, copied
  // from tests/test_web_usb_pairing_integration.py
  // ::test_w1_serial_ambiguous_refusal_reaches_ws_client_as_category_only.
  const RX_REFUSAL_FRAME = {
    type: 'error',
    message: 'audio_start: RX audio failed to start: usb_ambiguous',
    reason: 'usb_ambiguous',
  };
  const DEVICE_REASONS = ['usb_ambiguous', 'usb_topology_names', 'usb_topology_unavailable'];

  beforeEach(() => {
    vi.resetModules();
    vi.clearAllMocks();
    infoFetch.mockReset().mockResolvedValue(INFO_UNAVAILABLE);
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.useFakeTimers();
  });

  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  /** A bound controller reporting a REMOTE session: ready and current, with
   *  no session subprotocols. The refusal branch must not consult
   *  remote() — the toast is the same either way. */
  const remoteReadyBinding = () => ({
    remote: () => true,
    ready: () => true,
    epoch: () => 1,
    current: () => true,
    protocols: () => [] as string[],
    role: (): ControllerRole => 'primary',
  });

  /** Set the page hostname, start RX (the user's RX action) against a fresh
   *  socket, and return the pieces a refusal assertion needs. */
  async function rig(hostname: string, remoteBinding = false) {
    const host = hostname === 'localhost' ? hostname : `${hostname}:8080`;
    vi.stubGlobal('location', { protocol: 'http:', host, hostname });
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');
    const notify = vi.fn();
    audioManager.setOperatorNotifier(notify);
    if (remoteBinding) audioManager.setControllerBinding(remoteReadyBinding());
    audioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    return { audioManager, audio, notify, socket };
  }

  // A loopback page is NOT proof of station locality: the documented
  // `ssh -L 8080:localhost:8080` tunnel (docs/guide/remote-operation.md)
  // gives a remote user a localhost URL. The web UI therefore never guesses
  // from the page hostname or the controller mode — every USB pairing
  // refusal shows the one neutral toast, correct for a remote reader and
  // for whoever runs the station alike.
  it.each(DEVICE_REASONS)(
    'a loopback page gets the one neutral station-must-choose toast (%s)',
    async (reason) => {
      const { audioManager, audio, notify, socket } = await rig('localhost');
      serverText(socket, { ...RX_REFUSAL_FRAME, reason });
      expect(notify).toHaveBeenCalledWith(
        'error', expect.any(String), 'rxAudioStationDeviceNeeded',
      );
      expect(audioManager.rxEnabled).toBe(false);
      expect(audio.getAudioState().rxError).toBe(true);
    },
  );

  it.each(DEVICE_REASONS)(
    'a LAN page gets the same neutral toast (%s)',
    async (reason) => {
      const { audioManager, audio, notify, socket } = await rig('192.168.1.20');
      serverText(socket, { ...RX_REFUSAL_FRAME, reason });
      expect(notify).toHaveBeenCalledWith(
        'error', expect.any(String), 'rxAudioStationDeviceNeeded',
      );
      expect(audioManager.rxEnabled).toBe(false);
      expect(audio.getAudioState().rxError).toBe(true);
    },
  );

  it.each(DEVICE_REASONS)(
    'a remote control session gets the same neutral toast (%s)',
    async (reason) => {
      const { audioManager, audio, notify, socket } = await rig('192.168.1.20', true);
      serverText(socket, { ...RX_REFUSAL_FRAME, reason });
      expect(notify).toHaveBeenCalledWith(
        'error', expect.any(String), 'rxAudioStationDeviceNeeded',
      );
      expect(audioManager.rxEnabled).toBe(false);
      expect(audio.getAudioState().rxError).toBe(true);
    },
  );

  // MOR-4030 case C: another program holds the codec exclusively. The one
  // plain-words message, once per failure stretch (the refusal stops the RX
  // demand, so a repeated frame is ignored until the operator retries).
  it('device_in_use gets the in-use toast once and latches the refusal', async () => {
    const { audioManager, audio, notify, socket } = await rig('localhost');
    const frame = IN_USE_REFUSAL_FRAME;
    serverText(socket, frame);
    serverText(socket, frame);
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error', expect.any(String), 'rxAudioDeviceInUse',
    );
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);
  });

  it('device_in_use with a holder name gets the named toast with the program as a parameter', async () => {
    const { notify, socket } = await rig('localhost');
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device_in_use',
      reason: 'device_in_use',
      holder: 'wsjtx.exe',
    });
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error',
      "The radio's audio input is in use by wsjtx.exe. Close it, then turn the audio on again.",
      'rxAudioDeviceInUseBy',
      { program: 'wsjtx.exe' },
    );
  });

  it.each([
    ['a path', 'C:\\Users\\someone\\wsjtx.exe'],
    ['a unix path', '/home/someone/wsjtx'],
    ['an empty name', ''],
    ['a non-string', 42],
    ['a control character', 'ws\u0000jtx.exe'],
    ['an overlong name', 'a'.repeat(200) + '.exe'],
  ])('device_in_use with %s as the holder keeps the generic in-use toast', async (_label, holder) => {
    const { notify, socket } = await rig('localhost');
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device_in_use',
      reason: 'device_in_use',
      holder,
    });
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error',
      "The radio's audio input is in use by another program. Close it, then turn the audio on again.",
      'rxAudioDeviceInUse',
    );
  });

  // MOR-6256: on Linux the held card was never listed, so the frame's
  // additive detailReason tells "in use" from "not there"; the exact wire
  // frame the backend emits
  // (src/rigplane/web/handlers/audio.py: _notify_relay_start_failure).
  const CARD_HELD_TOAST_TEXT =
    "The radio's sound card is in use by another program. On the computer the radio is connected to, close programs that use sound: WSJT-X, browser tabs, the volume control window. If that does not help, turn this card off in the sound settings and try again.";

  it('device_in_use with detailReason card_held_not_listed gets the held-card toast', async () => {
    const { audioManager, audio, notify, socket } = await rig('localhost');
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device_in_use',
      reason: 'device_in_use',
      detailReason: 'card_held_not_listed',
    });
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith('error', CARD_HELD_TOAST_TEXT, 'rxAudioCardHeld');
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);
  });

  it.each([
    ['an unknown detail reason', 'held_by_pulseaudio'],
    ['a non-string detail reason', 42],
  ])('device_in_use with %s keeps the generic in-use toast', async (_label, detailReason) => {
    const { notify, socket } = await rig('localhost');
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device_in_use',
      reason: 'device_in_use',
      detailReason,
    });
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error',
      "The radio's audio input is in use by another program. Close it, then turn the audio on again.",
      'rxAudioDeviceInUse',
    );
  });

  // P22: Windows refused the open with E_ACCESSDENIED — another program
  // holds the endpoint or the microphone privacy toggle blocks it.
  const ACCESS_DENIED_TOAST_TEXT =
    "Another program is using the radio's audio device, or Windows privacy settings block access to it. Close the other program or allow microphone access, then reconnect.";

  it('device_access_denied gets the access-denied toast once and latches the refusal', async () => {
    const { audioManager, audio, notify, socket } = await rig('localhost');
    const frame = ACCESS_DENIED_REFUSAL_FRAME;
    serverText(socket, frame);
    serverText(socket, frame);
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error', ACCESS_DENIED_TOAST_TEXT, 'rxAudioAccessDenied',
    );
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);
  });

  it('a holder name never changes the toast of another reason', async () => {
    const { notify, socket } = await rig('localhost');
    serverText(socket, { ...RX_REFUSAL_FRAME, reason: 'other', holder: 'wsjtx.exe' });
    await vi.advanceTimersByTimeAsync(0);
    expect(notify).toHaveBeenCalledExactlyOnceWith('error', expect.any(String), 'rxAudioStartFailedOther');
  });

  it('a retry after a device_in_use refusal clears the latch and can fail again', async () => {
    const { audioManager, audio, notify, socket } = await rig('localhost');
    const frame = IN_USE_REFUSAL_FRAME;
    serverText(socket, frame);
    audioManager.startRx();
    expect(audio.getAudioState().rxError).toBe(false);
    serverText(FakeWebSocket.instances[FakeWebSocket.instances.length - 1], frame);
    expect(notify).toHaveBeenCalledTimes(2);
  });

  it('missing PortAudio explains installation once and stops automatic RX retries', async () => {
    const { audioManager, audio, notify, socket } = await rig('localhost');
    const frame = {
      type: 'error',
      message: 'audio_start: RX audio failed to start: Audio library missing',
      reason: 'audio_library_missing',
    };
    serverText(socket, frame);
    serverText(socket, frame);
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'error',
      expect.stringContaining('sudo apt install libportaudio2'),
      'rxAudioStartFailed',
      { reason: expect.stringContaining('sudo apt install libportaudio2') },
    );
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);
    const sent = socket.sent.length;
    await vi.advanceTimersByTimeAsync(30000);
    expect(socket.sent).toHaveLength(sent);
    expect(notify).toHaveBeenCalledTimes(1);
  });

  // MOR-5389: the categories that fell through to the generic line each say
  // what happened and what to try, straight from the frame.
  it.each([
    ['open_timeout', 'rxAudioOpenTimeout'],
    ['format', 'rxAudioFormatUnsupported'],
    ['radio_not_connected', 'rxAudioRadioNotConnected'],
    ['device_access_denied', 'rxAudioAccessDenied'],
  ])('the %s category gets its own advice without a read', async (reason, code) => {
    const { audioManager, audio, notify, socket } = await rig('localhost');
    serverText(socket, categoryRefusal(reason));
    expect(notify).toHaveBeenCalledExactlyOnceWith('error', expect.any(String), code);
    expect(infoFetch).not.toHaveBeenCalled();
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);
  });

  // `other` says only that Core has no category; the advice follows the
  // internal reason of the retained record.
  it.each([
    ['override_not_found', 'rxAudioDeviceChoiceStale', undefined],
    ['no_rx_device', 'rxAudioStationDeviceNeeded', undefined],
    ['no_tx_device', 'rxAudioStationDeviceNeeded', undefined],
    ['topology_mismatch', 'rxAudioStationDeviceNeeded', undefined],
    ['unclassified', 'rxAudioStartFailedOther', { reason: 'unclassified' }],
    ['future_reason', 'rxAudioStartFailedOther', { reason: 'future_reason' }],
  ] as const)('an `other` refusal whose record says %s gets the advice of that reason', async (detailReason, code, params) => {
    const { audioManager, audio, notify, socket } = await rig('localhost');
    serveInfoFailure(otherRecord(detailReason));
    serverText(socket, categoryRefusal('other'));
    await vi.advanceTimersByTimeAsync(0);
    expect(infoFetch).toHaveBeenCalledExactlyOnceWith('/api/v1/info', expect.objectContaining({ redirect: 'error' }));
    expect(notify).toHaveBeenCalledExactlyOnceWith('error', expect.any(String), code, ...(params ? [params] : []));
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);
  });

  it('an unknown category gets the unclassified advice with the reason its record carries', async () => {
    const { notify, socket } = await rig('localhost');
    serveInfoFailure({
      stage: 'rx_start', code: 'core_rx_start_failed', reason: 'future_class',
      detail: { reason: 'future_reason', candidates: null },
    });
    serverText(socket, categoryRefusal('future_class'));
    await vi.advanceTimersByTimeAsync(0);
    expect(notify).toHaveBeenCalledExactlyOnceWith(
      'error', expect.any(String), 'rxAudioStartFailedOther', { reason: 'future_reason' },
    );
  });

  const PRIVATE_DETAIL = 'USB Audio CODEC at C:\\Users\\someone, SN 1234567';
  it.each([
    ['the read fails', () => infoFetch.mockRejectedValue(new TypeError('Failed to fetch'))],
    ['a non-OK answer', () => serveInfoFailure(otherRecord('unclassified'), 503)],
    ['a body that is not JSON', () => infoFetch.mockResolvedValue({
      ok: true, status: 200, json: async () => { throw new SyntaxError('Unexpected token <'); },
    } as unknown as Response)],
    ['a null body', () => infoFetch.mockResolvedValue({
      ok: true, status: 200, json: async () => null,
    } as unknown as Response)],
    ['another failure\'s record', () => serveInfoFailure({
      stage: 'rx_recovery', code: 'core_rx_restore_failed', reason: 'retries_exhausted',
    })],
    ['a record of another category', () => serveInfoFailure({
      stage: 'rx_start', code: 'core_rx_start_failed', reason: 'open_timeout',
      detail: { reason: 'open_timeout', candidates: null },
    })],
    ['a record without a detail', () => serveInfoFailure({
      stage: 'rx_start', code: 'core_rx_start_failed', reason: 'other',
    })],
    ['a reason that is not a token', () => serveInfoFailure(otherRecord(PRIVATE_DETAIL))],
    ['a reason that is not a string', () => serveInfoFailure(otherRecord(42))],
  ] as const)('an `other` refusal shows the support-report advice without a reason after %s', async (_label, arrange) => {
    arrange();
    const { audio, notify, socket } = await rig('localhost');
    serverText(socket, categoryRefusal('other'));
    await vi.advanceTimersByTimeAsync(0);
    expect(notify).toHaveBeenCalledExactlyOnceWith('error', expect.any(String), 'rxAudioStartFailedOther');
    expect(JSON.stringify(notify.mock.calls)).not.toContain('someone');
    expect(audio.getAudioState().rxError).toBe(true);
  });

  it('the read gives up after its bound and the advice shows without the reason', async () => {
    infoFetch.mockImplementation((_path, init) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
    }));
    const { notify, socket } = await rig('localhost');
    serverText(socket, categoryRefusal('other'));
    await vi.advanceTimersByTimeAsync(4999);
    expect(notify).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(notify).toHaveBeenCalledExactlyOnceWith('error', expect.any(String), 'rxAudioStartFailedOther');
  });

  it('a frame without a category gets the unclassified advice without a read', async () => {
    const { audio, notify, socket } = await rig('localhost');
    serverText(socket, { type: 'error', message: 'audio_start: RX audio failed to start: device busy' });
    expect(notify).toHaveBeenCalledExactlyOnceWith('error', expect.any(String), 'rxAudioStartFailedOther');
    expect(infoFetch).not.toHaveBeenCalled();
    expect(audio.getAudioState().rxError).toBe(true);
  });

  it.each(['retry', 'stop'] as const)(
    'the advice of a superseded attempt is dropped when the operator starts a %s while the record is read',
    async (action) => {
      let finish!: () => void;
      infoFetch.mockImplementation(() => new Promise<Response>((resolve) => {
        finish = () => resolve({
          ok: true, status: 200, json: async () => ({ audioReceive: { schemaVersion: 1, failure: otherRecord('unclassified') } }),
        } as Response);
      }));
      const { audioManager, notify, socket } = await rig('localhost');
      serverText(socket, categoryRefusal('other'));
      expect(notify).not.toHaveBeenCalled();
      if (action === 'retry') audioManager.startRx();
      else audioManager.stopRx();
      finish();
      await vi.advanceTimersByTimeAsync(0);
      expect(notify).not.toHaveBeenCalled();
    },
  );
});

describe('RX refusal toast through the real runtime notification path (MOR-3823)', () => {
  // The exact refusal frame the backend emits, verbatim from the Python
  // integration test
  // tests/test_web_usb_pairing_integration.py
  // ::test_w1_serial_ambiguous_refusal_reaches_ws_client_as_category_only
  // (the W1-recording E2E that drives a real pairing refusal out the audio
  // WebSocket).
  const RX_REFUSAL_FRAME = {
    type: 'error',
    message: 'audio_start: RX audio failed to start: usb_ambiguous',
    reason: 'usb_ambiguous',
  };
  // The neutral wording every client must render (en-US catalog entry for
  // `core.toast.rxAudioStationDeviceNeeded`): no flags, no paths, correct
  // for a remote reader and for whoever runs the station.
  const NEUTRAL_TOAST_TEXT =
    'The radio\'s audio devices could not be paired automatically. The station\'s audio device has to be chosen on the station computer — whoever runs the station can do it in its audio device settings.';

  let host: HTMLDivElement;
  let app: ReturnType<typeof mount> | null = null;

  beforeEach(() => {
    vi.clearAllMocks();
    infoFetch.mockReset().mockResolvedValue(INFO_UNAVAILABLE);
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    // Loopback on purpose: even a localhost page must render the neutral
    // wording (an `ssh -L` tunnel puts a remote user on a localhost URL).
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost', hostname: 'localhost' });
    host = document.createElement('div');
    document.body.appendChild(host);
    localStorage.clear();
    _resetLocale();
    setLocale('en-US');
  });

  afterEach(() => {
    if (app) {
      unmount(app);
      app = null;
    }
    host.remove();
    runtimeBoundAudioManager.destroy();
    vi.unstubAllGlobals();
  });

  function renderedErrorToasts(): string[] {
    return Array.from(host.querySelectorAll('.toast.error .toast-msg')).map(
      (el) => el.textContent?.trim() ?? '',
    );
  }

  it('renders the neutral localized toast from the user RX action through the production notifier binding', () => {
    // The REAL runtime module was imported statically above: its
    // module-scope singleton constructor ran the production binding
    //   audioManager.setOperatorNotifier((level, message, code) =>
    //     transport.emitLocalNotification(level, message, code))
    // (frontend-runtime.ts), over the REAL ws-client notification bus, the
    // REAL i18n catalogs and the REAL Toast component. This test installs no
    // notifier of its own: remove that binding and nothing renders.
    app = mount(Toast, { target: host });
    flushSync();

    // The user's RX action; the server then refuses with the exact Python
    // integration-test frame above.
    runtimeBoundAudioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, RX_REFUSAL_FRAME);
    flushSync();

    expect(renderedErrorToasts()).toEqual([NEUTRAL_TOAST_TEXT]);
  });

  it('renders the missing-library installation guidance through the production notifier', () => {
    app = mount(Toast, { target: host });
    flushSync();
    runtimeBoundAudioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: Audio library missing',
      reason: 'audio_library_missing',
    });
    flushSync();
    expect(renderedErrorToasts()).toEqual([
      expect.stringContaining('sudo apt install libportaudio2'),
    ]);
  });

  it.each([
    ['en-US', 'The radio\'s audio input is in use by another program. Close it, then turn the audio on again.'],
    ['ru-RU', 'Звуковой вход радио занят другой программой. Закройте её, затем включите аудио снова.'],
    ['ja-JP', '無線機の音声入力は別のプログラムが使用中です。そのプログラムを閉じてから、オーディオをもう一度オンにしてください。'],
  ])('renders the in-use sentence in %s through the real runtime path', (locale, text) => {
    setLocale(locale as 'en-US' | 'ru-RU' | 'ja-JP');
    app = mount(Toast, { target: host });
    flushSync();

    runtimeBoundAudioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, IN_USE_REFUSAL_FRAME);
    flushSync();

    expect(renderedErrorToasts()).toEqual([text]);
  });

  it.each([
    ['en-US', 'The radio\'s sound card is in use by another program. On the computer the radio is connected to, close programs that use sound: WSJT-X, browser tabs, the volume control window. If that does not help, turn this card off in the sound settings and try again.'],
    ['ru-RU', 'Звуковая карта радио занята другой программой. На компьютере, к которому подключено радио, закройте программы со звуком: WSJT-X, вкладки браузера, окно громкости. Если не помогло, выключите эту карту в настройках звука и попробуйте снова.'],
    ['ja-JP', '無線機のサウンドカードは別のプログラムが使用中です。無線機を接続しているパソコンで、音声を使うプログラム（WSJT-X、ブラウザーのタブ、音量調整のウィンドウ）を閉じてください。解決しない場合は、サウンド設定でこのカードをオフにして、もう一度お試しください。'],
  ])('renders the held-card sentence in %s through the real runtime path', (locale, text) => {
    setLocale(locale as 'en-US' | 'ru-RU' | 'ja-JP');
    app = mount(Toast, { target: host });
    flushSync();

    runtimeBoundAudioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device_in_use',
      reason: 'device_in_use',
      detailReason: 'card_held_not_listed',
    });
    flushSync();

    expect(renderedErrorToasts()).toEqual([text]);
  });

  it.each([
    ['en-US', 'Another program is using the radio\'s audio device, or Windows privacy settings block access to it. Close the other program or allow microphone access, then reconnect.'],
    ['ru-RU', 'Другая программа использует звуковое устройство радио, или параметры конфиденциальности Windows блокируют доступ к нему. Закройте другую программу или разрешите доступ к микрофону, затем переподключитесь.'],
    ['ja-JP', '別のプログラムが無線機の音声デバイスを使用しているか、Windowsのプライバシー設定がアクセスをブロックしています。他のプログラムを閉じるか、マイクへのアクセスを許可してから、再接続してください。'],
  ])('renders the access-denied sentence in %s through the real runtime path', (locale, text) => {
    setLocale(locale as 'en-US' | 'ru-RU' | 'ja-JP');
    app = mount(Toast, { target: host });
    flushSync();

    runtimeBoundAudioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, ACCESS_DENIED_REFUSAL_FRAME);
    flushSync();

    expect(renderedErrorToasts()).toEqual([text]);
  });

  // MOR-5389: the sentences of the categories that had no advice of their
  // own, pinned per shipped locale.
  it.each([
    ['en-US', 'open_timeout',
      'The radio\'s audio device did not answer in time. Unplug the USB cable and plug it back in, or restart the radio, then turn the audio on again.'],
    ['ru-RU', 'open_timeout',
      'Звуковое устройство радио не ответило вовремя. Отсоедините USB-кабель и подключите его снова или перезапустите радио, затем включите аудио снова.'],
    ['ja-JP', 'open_timeout',
      '無線機の音声デバイスが時間内に応答しませんでした。USB ケーブルを抜き差しするか、無線機を再起動してから、オーディオをもう一度オンにしてください。'],
    ['en-US', 'format',
      'The radio\'s audio device does not accept the audio format RigPlane asked for. Choose another audio device or sample rate for the radio, then turn the audio on again.'],
    ['ru-RU', 'format',
      'Звуковое устройство радио не принимает формат звука, который запросил RigPlane. Выберите для радио другое звуковое устройство или частоту дискретизации, затем включите аудио снова.'],
    ['ja-JP', 'format',
      '無線機の音声デバイスは、RigPlane が要求した音声フォーマットを受け付けません。無線機に別の音声デバイスまたはサンプルレートを選んでから、オーディオをもう一度オンにしてください。'],
    ['en-US', 'radio_not_connected',
      'The radio is not answering, so its audio could not start. Check that the radio is on and its cable is connected, then turn the audio on again.'],
    ['ru-RU', 'radio_not_connected',
      'Радио не отвечает, поэтому звук не удалось запустить. Проверьте, что радио включено и кабель подключён, затем включите аудио снова.'],
    ['ja-JP', 'radio_not_connected',
      '無線機が応答していないため、音声を開始できませんでした。無線機の電源とケーブルの接続を確認してから、オーディオをもう一度オンにしてください。'],
  ])('renders in %s the refusal sentence of %s through the real runtime path', (locale, reason, text) => {
    setLocale(locale as 'en-US' | 'ru-RU' | 'ja-JP');
    app = mount(Toast, { target: host });
    flushSync();

    runtimeBoundAudioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, categoryRefusal(reason));
    flushSync();

    expect(renderedErrorToasts()).toEqual([text]);
  });

  it.each([
    ['en-US', 'override_not_found',
      'The audio device chosen for the radio was not found. Choose it again in the audio device settings on the station computer, then turn the audio on again.'],
    ['ru-RU', 'override_not_found',
      'Выбранное для радио звуковое устройство не найдено. Выберите его заново в настройках звуковых устройств на компьютере станции, затем включите аудио снова.'],
    ['ja-JP', 'no_rx_device',
      '無線機の音声デバイスを自動でペアリングできませんでした。ステーションの音声デバイスはステーションのコンピューターで選択する必要があります。ステーションを運用している方が音声デバイス設定から選択できます。'],
    // A reason Core has no advice for: the operator is asked for a support
    // report, and the toast names the reason after the sentence.
    ['en-US', 'unclassified',
      'Radio audio could not start. If it repeats, send a support report from the station. — unclassified'],
    ['ru-RU', 'future_reason',
      'Не удалось запустить звук радио. Если проблема повторится, отправьте отчёт для поддержки со станции. — future_reason'],
    ['ja-JP', 'unclassified',
      '音声を開始できませんでした。同じ問題が続く場合は、ステーションからサポートレポートを送信してください。 — unclassified'],
  ])('renders in %s the advice an `other` refusal reads for %s', async (locale, detailReason, text) => {
    setLocale(locale as 'en-US' | 'ru-RU' | 'ja-JP');
    serveInfoFailure(otherRecord(detailReason));
    app = mount(Toast, { target: host });
    flushSync();

    runtimeBoundAudioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, categoryRefusal('other'));
    await vi.waitFor(() => expect(renderedErrorToasts()).toEqual([text]));
  });

  it.each([
    ['en-US', 'The radio\'s audio input is in use by wsjtx.exe. Close it, then turn the audio on again.'],
    ['ru-RU', 'Звуковой вход радио занят программой wsjtx.exe. Закройте её, затем включите аудио снова.'],
    ['ja-JP', '無線機の音声入力は wsjtx.exe が使用中です。そのプログラムを閉じてから、オーディオをもう一度オンにしてください。'],
  ])('renders the named in-use sentence in %s through the real runtime path', (locale, text) => {
    setLocale(locale as 'en-US' | 'ru-RU' | 'ja-JP');
    app = mount(Toast, { target: host });
    flushSync();

    runtimeBoundAudioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device_in_use',
      reason: 'device_in_use',
      holder: 'wsjtx.exe',
    });
    flushSync();

    expect(renderedErrorToasts()).toEqual([text]);
  });

  it('renders nothing when the runtime notifier binding was never installed', async () => {
    // A fresh module registry without the frontend-runtime import: the
    // audio manager's notifier is null, so a refusal cannot reach the
    // mounted Toast. Documents that the binding — and only the binding —
    // carries the refusal to the operator.
    vi.resetModules();
    const { audioManager: unboundAudioManager } = await import('../audio-manager');
    app = mount(Toast, { target: host });
    flushSync();

    unboundAudioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, RX_REFUSAL_FRAME);
    flushSync();

    expect(host.querySelectorAll('.toast')).toHaveLength(0);
    unboundAudioManager.destroy();
  });
});

describe('real capture results after manager stop (MOR-3753)', () => {
  let savedMic: typeof import('../tx-mic');
  let secureContext: PropertyDescriptor | undefined;
  let track: EventTarget & { stop: ReturnType<typeof vi.fn>; readyState: string };
  let capture: ReturnType<typeof vi.fn<() => Promise<MediaStream>>>;
  const setSecure = (value: boolean) => Object.defineProperty(window, 'isSecureContext', {
    configurable: true, value,
  });
  const enablePcm = (sampleRate = 48000) => vi.stubGlobal('AudioContext', class {
    sampleRate = sampleRate;
    destination = {};
    close = vi.fn(async () => {});
    createMediaStreamSource = () => ({ connect: vi.fn(), disconnect: vi.fn() });
    createScriptProcessor = () => ({ connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null });
  });
  const stream = () => ({ getTracks: () => [track], getAudioTracks: () => [track] }) as unknown as MediaStream;
  const refuse = (reason: 'insecure' | 'unsupported') => { if (reason === 'insecure') setSecure(false); };
  async function rig() {
    const { audioManager } = await import('../audio-manager');
    const { getAudioState } = await import('../../stores/audio.svelte');
    return { audioManager, getAudioState };
  }

  beforeEach(async () => {
    savedMic = await import('../tx-mic');
    vi.doMock('../tx-mic', () => vi.importActual<typeof import('../tx-mic')>('../tx-mic'));
    vi.resetModules();
    secureContext = Object.getOwnPropertyDescriptor(window, 'isSecureContext');
    setSecure(true);
    track = Object.assign(new EventTarget(), { stop: vi.fn(), readyState: 'live' });
    capture = vi.fn<() => Promise<MediaStream>>().mockImplementation(async () => stream());
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: capture } });
    for (const key of ['AudioEncoder', 'MediaStreamTrackProcessor', 'AudioContext', 'webkitAudioContext']) {
      vi.stubGlobal(key, undefined);
    }
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
  });
  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.unstubAllGlobals();
    if (secureContext) Object.defineProperty(window, 'isSecureContext', secureContext);
    else Reflect.deleteProperty(window, 'isSecureContext');
    vi.doMock('../tx-mic', () => savedMic);
    vi.resetModules();
  });

  it.each(['insecure', 'unsupported'] as const)('explicit stop supersedes a fulfilled %s refusal', async (reason) => {
    const { audioManager, getAudioState } = await rig();
    refuse(reason);
    const pending = audioManager.startTx();
    audioManager.stopTx();
    await pending;
    expect(getAudioState().txError).toBe(false);
    expect(audioManager.txEnabled).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it.each(['insecure', 'unsupported'] as const)('a stopped %s result cannot contaminate the pending retry', async (reason) => {
    const { audioManager, getAudioState } = await rig();
    refuse(reason);
    const obsolete = audioManager.startTx();
    audioManager.stopTx();
    setSecure(true);
    enablePcm();
    let resolveCapture!: (value: MediaStream) => void;
    capture.mockImplementationOnce(() => new Promise<MediaStream>((resolve) => { resolveCapture = resolve; }));
    const retry = audioManager.startTx();
    await obsolete;
    expect(getAudioState().txError).toBe(false);
    resolveCapture(stream());
    await expect(retry).resolves.toBeNull();
    expect(getAudioState().txError).toBe(false);
    expect(audioManager.txEnabled).toBe(true);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it.each(['insecure', 'unsupported'] as const)('a current %s refusal still latches failure', async (reason) => {
    const { audioManager, getAudioState } = await rig();
    refuse(reason);
    expect(await audioManager.startTx()).toBe(
      reason === 'insecure' ? 'insecure context' : 'microphone capture not supported',
    );
    expect(getAudioState().txError).toBe(true);
    expect(audioManager.txEnabled).toBe(false);
  });

  it('a current PCM refusal still latches when TxMic internally tears capture down', async () => {
    const { audioManager, getAudioState } = await rig();
    enablePcm(44100);
    await expect(audioManager.startTx()).resolves.toBe('unsupported mic sample rate 44100 Hz');
    expect(track.stop).toHaveBeenCalledOnce();
    expect(getAudioState().txError).toBe(true);
    expect(audioManager.txEnabled).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });
});

/* MOR-1822 — a socket death is not an ended attempt. The latching `rxError`
 * fires on every death (the status-bar chip still reads it), but the LIVE
 * "connecting" indication keys on `rxAttemptFailed`: it stays false while a
 * retry (or the recovery) is still scheduled, and turns true only at a point
 * with nothing after it — a server refusal, a given-up recovery, or a close
 * that schedules no retry. Reads go through the real stores, like the
 * first-frame wait above. */
describe('AudioManager RX attempt end is separate from a socket death (MOR-1822)', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.clearAllMocks();
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost' });
    vi.useFakeTimers();
  });

  afterEach(async () => {
    const { audioManager } = await import('../audio-manager');
    audioManager.destroy();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('a close before the first frame leaves the attempt open while a retry is scheduled', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');
    const silence = await import('../../stores/rx-silence.svelte');

    audioManager.startRx();
    const first = FakeWebSocket.instances[0];
    first.open();
    expect(silence.isRxAudioStreaming()).toBe(false);

    // No frame arrived yet: the drop latches the chip fault, but the attempt
    // stays open — a retry is already scheduled.
    first.onclose?.({ code: 1006, reason: '' });
    expect(audio.getAudioState().rxError).toBe(true);
    expect(audio.getAudioState().rxAttemptFailed).toBe(false);
    expect(silence.isRxAudioStreaming()).toBe(false);

    vi.advanceTimersByTime(600);
    const second = FakeWebSocket.instances[1];
    expect(second).toBeDefined();
    expect(audio.getAudioState().rxAttemptFailed).toBe(false);

    second.open();
    expect(audio.getAudioState().rxAttemptFailed).toBe(false);

    audioManager.stopRx();
    expect(audio.getAudioState().rxAttemptFailed).toBe(false);
  });

  it('a server refusal ends the attempt; a new attempt reopens it', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    audioManager.startRx();
    const socket = FakeWebSocket.instances[0];
    socket.open();
    serverText(socket, {
      type: 'error',
      message: 'audio_start: RX audio failed to start: device busy',
    });
    expect(audioManager.rxEnabled).toBe(false);
    expect(audio.getAudioState().rxError).toBe(true);
    expect(audio.getAudioState().rxAttemptFailed).toBe(true);

    // A new LIVE request supersedes the ended one.
    audioManager.startRx();
    expect(audio.getAudioState().rxAttemptFailed).toBe(false);
    expect(audioManager.rxEnabled).toBe(true);
  });

  it('a given-up recovery ends the attempt', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');
    const binding: AudioControllerBinding = {
      remote: () => false,
      ready: () => true,
      epoch: () => 7,
      current: () => true,
      protocols: () => ['key'],
      role: () => 'primary',
      recover: async () => ({ stopped: 'unanswered' as const }),
    };
    audioManager.setControllerBinding(binding);

    audioManager.startRx();
    const first = FakeWebSocket.instances[0];
    // Never opened: the close carries the keyed refusal into the re-auth
    // retry, which gives recovery up at once.
    first.onclose?.({ code: 1006, reason: '' });
    expect(audio.getAudioState().rxAttemptFailed).toBe(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(audio.getAudioState().rxAttemptFailed).toBe(true);
  });

  it('a late 401 from a superseded probe does not fail the new attempt (MOR-1822)', async () => {
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    let resolveProbe!: (outcome: { stopped: 'unauthorized' }) => void;
    const binding: AudioControllerBinding = {
      remote: () => false,
      ready: () => true,
      epoch: () => 7,
      current: () => true,
      protocols: () => ['key'],
      role: () => 'primary',
      recover: () => new Promise<{ stopped: 'unauthorized' }>((resolve) => { resolveProbe = resolve; }),
    };
    audioManager.setControllerBinding(binding);

    audioManager.startRx();
    const first = FakeWebSocket.instances[0];
    // Never opened: the close carries the keyed refusal into the re-auth
    // probe, which stays in flight.
    first.onclose?.({ code: 1006, reason: '' });
    expect(audio.getAudioState().rxAttemptFailed).toBe(false);

    // LIVE off and on again while the old probe is still in flight: the new
    // attempt has its own socket, still opening.
    audioManager.stopRx();
    audioManager.startRx();
    expect(FakeWebSocket.instances[1]).toBeDefined();

    // The old probe answers 401 late: the new attempt must stay connecting.
    resolveProbe({ stopped: 'unauthorized' });
    await vi.advanceTimersByTimeAsync(0);
    expect(audioManager.rxEnabled).toBe(true);
    expect(audio.getAudioState().rxAttemptFailed).toBe(false);
  });

  it('a close that schedules no retry ends the attempt', async () => {
    const { installBundle } = await import('../../transport/transport-bundle');
    const { audioManager } = await import('../audio-manager');
    const audio = await import('../../stores/audio.svelte');

    // A non-websocket bundle never reconnects on its own.
    let fireClose: TransportCloseHandler | null = null;
    installBundle({
      kind: 'datachannel',
      apiFetch: async () => ({} as Response),
      openChannel: () => ({
        state: 'connecting' as const,
        attachedProtocol: '',
        open: () => undefined,
        send: () => undefined,
        close: () => undefined,
        onOpen: () => () => undefined,
        onText: () => () => undefined,
        onBinary: () => () => undefined,
        onError: () => () => undefined,
        onClose: (handler: TransportCloseHandler) => {
          fireClose = handler;
          return () => { fireClose = null; };
        },
      }),
    });

    audioManager.startRx();
    expect(fireClose).not.toBeNull();
    fireClose!({ code: 1006, reason: '', wasClean: false });
    expect(audio.getAudioState().rxError).toBe(true);
    expect(audio.getAudioState().rxAttemptFailed).toBe(true);
  });
});

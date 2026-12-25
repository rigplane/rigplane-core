/**
 * MOR-5728 production runtime replay. Only HTTP/WebSocket and audio hardware are faked.
 * Controller/attach replies: tests/fixtures/host-api-v3-wire.json, replayed by
 * tests/test_web_controller.py::test_reauth_controller_and_media_documents.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { RxAudioFocus, RxPlaybackDiagnostics, RxPlayer } from '../rx-player';
import type { TxCaptureFailure } from '../tx-mic';
import hostWire from '../../../../../tests/fixtures/host-api-v3-wire.json';
import { scopeWire } from '../../runtime/__tests__/scope-wire-fixture';
import stateWire from '../../transport/__tests__/fixtures/state-wire-goldens.json';
import { MockWebSocket, instances } from '../../transport/__tests__/support/fake-ws-backend';

// Hoisted: the audio-manager import instantiates RxPlayer/TxMic at module load.
const { rxStart, rxStop, rxFlush, rxFeed } = vi.hoisted(() => ({
  rxStart: vi.fn(),
  rxStop: vi.fn(),
  rxFlush: vi.fn(),
  rxFeed: vi.fn(),
}));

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
    feed = rxFeed;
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

const KEY1 = hostWire.controllerGrantRemote.controller_key;
const KEY2 = 'b'.repeat(64);
const token = (key: string) => `rigplane-controller-v1.${key}`;
const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

class ControllerSocket extends MockWebSocket {
  static generations = new Map<string, number>();
  send(data: string) {
    super.send(data);
    if (JSON.parse(data).type === 'controller_heartbeat') {
      this.simulateMessage(JSON.stringify({ ...hostWire.controllerHeartbeatRemote,
        generation: ControllerSocket.generations.get(this.protocol) }));
    }
  }
}

const settle = () => vi.advanceTimersByTimeAsync(0);
const socket = (kind: 'ws' | 'audio' | 'scope') => {
  const value = instances.filter(item => new URL(item.url, 'https://station.test').pathname === `/api/v1/${kind}`).at(-1);
  expect(value).toBeDefined();
  return value!;
};

describe('production runtime controller recovery (MOR-5728)', () => {
  let posts: number;
  let invalid: boolean;
  let refuseClaim: boolean;
  let firstClaimLost: boolean;
  let cleanup: (() => Promise<void>) | undefined;
  let reads: string[];
  let mode: 'local' | 'remote';
  /** MOR-5837: grant probes seen by the station, and a gateway's status answering in its place. */
  let probes: number;
  let gateway: number | null;

  beforeEach(() => {
    vi.resetModules(); vi.clearAllMocks(); vi.useFakeTimers();
    mode = 'remote'; ControllerSocket.generations.clear();
    instances.length = 0; posts = 0; invalid = false; refuseClaim = false; firstClaimLost = false; cleanup = undefined; reads = [];
    probes = 0; gateway = null;
    vi.stubGlobal('WebSocket', ControllerSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
    vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
      if (path === '/api/v1/controller') {
        if (init?.method !== 'POST' && new Headers(init?.headers).has('X-RigPlane-Controller')) {
          probes += 1;
          if (gateway !== null) return reply({}, gateway);
        }
        if (init?.method === 'POST') {
          posts += 1;
          if (firstClaimLost && posts === 1) throw new TypeError('Failed to fetch');
          if (refuseClaim) return reply(hostWire.controllerBusyRefusal, 409);
          invalid = false;
          const document = mode === 'remote' ? hostWire.controllerGrantRemote : hostWire.controllerGrant;
          const grant = { ...document, controller_key: posts === 1 ? KEY1 : KEY2,
            generation: mode === 'remote' ? document.generation + posts - 1 : document.generation };
          ControllerSocket.generations.set(token(grant.controller_key), grant.generation);
          return reply(grant, 201);
        }
        if (mode === 'local') return reply(hostWire.controllerStatus);
        if (new Headers(init?.headers).has('X-RigPlane-Controller')) {
          // A remote station refuses a stale key here, as it does on an upgrade.
          return invalid ? reply(hostWire.controllerInvalidRefusal, 403) : reply({
            ...hostWire.controllerStatusRemoteHeld, generation: hostWire.controllerGrantRemote.generation + posts - 1,
          });
        }
        return reply(hostWire.controllerStatusRemoteIdle);
      }
      if (path === '/api/v1/managed-transmit') {
        reads.push(new Headers(init?.headers).get('X-RigPlane-Controller') ?? '');
        // Only a local station checks the key on this read (MOR-5768): a remote
        // one serves it, and refuses a stale key on the controller status read.
        return invalid && mode === 'local' ? reply(hostWire.controllerInvalidRefusal, 403) : reply({});
      }
      if (path === '/api/v1/capabilities') return reply(caps());
      // A remote station refuses a command that carries no live key, transmission-ending
      // ones aside. Only the keyless row below sends a command, and it states that.
      if (path === '/api/v1/commands' && invalid) return reply(hostWire.controllerInvalidRefusal, 403);
      return reply({});
    }));
  });

  afterEach(async () => {
    await cleanup?.();
    const { audioManager } = await import('../audio-manager');
    const transport = await import('../../transport/ws-client');
    const { controllerClient } = await import('../../transport/controller-client');
    audioManager.destroy(); transport.disconnectAll(); await controllerClient.release();
    vi.unstubAllGlobals(); vi.useRealTimers();
  });

  function caps() {
    return { ...structuredClone(stateWire['IC-7610'].capabilities), audio: true, scope: true,
      capabilities: ['audio', 'scope'], scopeSource: 'hardware',
      scopeSources: ['radio'], scopeDefaultSourceId: 'radio' };
  }

  async function rig() {
    const { runtime, presentationResources } = await import('../../runtime/frontend-runtime');
    const { audioManager } = await import('../audio-manager');
    const transport = await import('../../transport/ws-client');
    const { controllerClient } = await import('../../transport/controller-client');
    const { setCapabilities, getCapabilities } = await import('../../stores/capabilities.svelte');
    const { validateCapabilities } = await import('../../types/capabilities');
    const notices: string[] = [];
    transport.onMessage(message => {
      if (message.type === 'notification') notices.push(String(message.code));
    });
    const boot = runtime.bootstrap();
    await settle(); socket('ws').simulateOpen(); cleanup = await boot;
    const publish = () => setCapabilities(validateCapabilities(caps()));
    expect(publish()).toBe(true);
    return { runtime, audioManager, presentationResources, controllerClient, notices, publish, getCapabilities };
  }

  async function demand(kind: 'audio' | 'scope') {
    const env = await rig();
    if (kind === 'audio') env.runtime.setRxLive(true);
    else env.runtime.acquireHardwareScope('reauth-test');
    await settle(); socket(kind).simulateOpen(); await settle();
    socket(kind).simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    expect(socket(kind).protocol).toBe(token(KEY1));
    return env;
  }

  it.each(['audio', 'scope'] as const)('%s resumes with the fresh key through runtime teardown and resource restart', async kind => {
    const env = await demand(kind);
    invalid = true;
    socket(kind).simulateClose(); await settle();
    expect(posts).toBe(2);
    expect(env.getCapabilities()).toBeNull();
    if (kind === 'audio') expect(env.audioManager.rxEnabled).toBe(false);
    expect(env.notices).toEqual([]);
    expect(socket('ws').protocol).toBe(token(KEY2));
    socket('ws').simulateOpen(); env.publish(); await settle();
    const fresh = socket(kind);
    expect(fresh.protocol).toBe(token(KEY2));
    fresh.simulateOpen(); await settle();
    expect(env.notices).toEqual([]);
    expect(posts).toBe(2);
    if (kind === 'audio') {
      expect(env.runtime.rxEnabled).toBe(true);
      const frame = new ArrayBuffer(8); fresh.simulateMessage(frame);
      expect(rxFeed).toHaveBeenCalledWith(frame);
      expect(fresh.sent.map(raw => JSON.parse(raw)).some(message => message.type === 'audio_start' && message.direction === 'rx')).toBe(true);
    } else {
      expect(env.runtime.scope.hardwareScopeConnected).toBe(true);
      const sink = vi.fn(); const stop = env.runtime.scope.stream('hardware').subscribe(sink);
      fresh.simulateMessage(scopeWire({ sourceId: 'radio', epoch: 2, seq: 1 }));
      expect(sink).toHaveBeenCalledTimes(1);
      expect(env.runtime.scope.hardwareScopeFrameLive).toBe(true);
      stop();
    }
  });

  it.each(['audio', 'scope'] as const)('%s reports a refused fresh-key retry exactly once across resource retirement', async kind => {
    const env = await demand(kind);
    invalid = true; socket(kind).simulateClose(); await settle();
    expect(posts).toBe(2); expect(env.getCapabilities()).toBeNull();
    socket('ws').simulateOpen(); env.publish(); await settle();
    expect(socket(kind).protocol).toBe(token(KEY2));
    socket(kind).simulateClose(); await settle();
    expect(env.notices).toEqual([kind === 'audio' ? 'audioRefusedNoReason' : 'scopeRefusedNoReason']);
    await vi.advanceTimersByTimeAsync(2500); socket(kind).simulateClose(); await settle();
    expect(posts).toBe(2); expect(env.notices).toHaveLength(1);
    const { clearCapabilities } = await import('../../stores/capabilities.svelte');
    const retired = socket(kind);
    clearCapabilities(); await settle(); env.publish(); await settle();
    const restarted = socket(kind);
    expect(restarted).not.toBe(retired);
    expect(restarted.protocol).toBe(token(KEY2));
    restarted.simulateClose(); await settle();
    expect(posts).toBe(2); expect(env.notices).toHaveLength(1);
  });

  it.each([['local', 'audio'], ['local', 'scope'], ['remote', 'audio'], ['remote', 'scope']] as const)('%s %s retains the final claim refusal notification after production teardown', async (selectedMode, kind) => {
    mode = selectedMode;
    const env = await demand(kind);
    invalid = true; refuseClaim = true;
    socket(kind).simulateClose(); await settle();
    expect(posts).toBe(2); expect(env.getCapabilities()).toBeNull();
    expect(env.notices).toEqual([kind === 'audio' ? 'audioRefusedByStation' : 'scopeRefusedByStation']);
    await vi.advanceTimersByTimeAsync(2500);
    expect(posts).toBe(2); expect(env.notices).toHaveLength(1);
  });

  it.each([['local', 'audio'], ['local', 'scope'], ['remote', 'audio'], ['remote', 'scope']] as const)('%s %s retains a healthy grant and its heartbeat on a transient handshake failure', async (selectedMode, kind) => {
    mode = selectedMode;
    const env = await demand(kind);
    const epoch = env.controllerClient.epoch;
    const primary = socket('ws'); const sent = primary.sent.length;
    refuseClaim = true;
    socket(kind).simulateClose(); await settle();
    await vi.advanceTimersByTimeAsync(2100);
    expect(posts).toBe(1); expect(env.controllerClient.headers()).toEqual({ 'X-RigPlane-Controller': KEY1 });
    expect(env.controllerClient.epoch).toBe(epoch);
    expect(primary.readyState).toBe(MockWebSocket.OPEN); expect(primary.sent.length).toBeGreaterThan(sent);
    expect(env.notices).toEqual([]);
  });

  it('a remote station serves a managed-transmit read with a stale key: no claim, no notice', async () => {
    const env = await rig();
    const { apiFetch } = await import('../../api/api-fetch');
    invalid = true;
    expect((await apiFetch('/api/v1/managed-transmit')).status).toBe(200);
    expect(reads).toEqual([KEY1]); expect(posts).toBe(1); expect(env.notices).toEqual([]);
  });

  it('retries a stale local managed-transmit HTTP read once with the fresh credential, silently', async () => {
    mode = 'local';
    const env = await rig();
    const { apiFetch } = await import('../../api/api-fetch');
    invalid = true;
    const operation = apiFetch('/api/v1/managed-transmit');
    await settle();
    expect(posts).toBe(2); expect(env.notices).toEqual([]);
    socket('ws').simulateOpen();
    expect((await operation).ok).toBe(true);
    expect(reads).toEqual([KEY1, KEY2]);
    expect(env.notices).toEqual([]);
  });

  it('reports only the final HTTP refusal, with one claim and one request retry', async () => {
    mode = 'local';
    const env = await rig();
    const { apiFetch } = await import('../../api/api-fetch');
    const { ControllerClientError } = await import('../../transport/controller-client');
    invalid = true;
    const operation = apiFetch('/api/v1/managed-transmit');
    const rejected = expect(operation).rejects.toBeInstanceOf(ControllerClientError);
    await settle(); expect(env.notices).toEqual([]);
    invalid = true; socket('ws').simulateOpen(); await rejected;
    expect(posts).toBe(2); expect(reads).toEqual([KEY1, KEY2]);
    expect(env.notices).toEqual(['controllerInvalid']);
  });

  it('a failed HTTP claim reports its typed busy code once without retrying the read', async () => {
    mode = 'local';
    const env = await rig();
    const { apiFetch } = await import('../../api/api-fetch');
    invalid = true; refuseClaim = true;
    await expect(apiFetch('/api/v1/managed-transmit')).rejects.toMatchObject({ code: 'controller_busy' });
    expect(posts).toBe(2); expect(reads).toEqual([KEY1]); expect(env.notices).toEqual(['controllerBusy']);
  });

  it('concurrent HTTP and media refusals share one claim', async () => {
    mode = 'local';
    const env = await demand('audio');
    const { apiFetch } = await import('../../api/api-fetch');
    invalid = true;
    const operation = apiFetch('/api/v1/managed-transmit');
    socket('audio').simulateClose(); await settle();
    expect(posts).toBe(2); expect(env.notices).toEqual([]);
    socket('ws').simulateOpen(); env.publish(); await operation; await settle();
    socket('audio').simulateOpen();
    expect(posts).toBe(2); expect(env.notices).toEqual([]);
  });

  it('the first keyless audio attach stays quiet before a controller binding exists', async () => {
    const { audioManager } = await import('../audio-manager');
    const notify = vi.fn(); audioManager.setOperatorNotifier(notify);
    audioManager.startRx();
    expect(socket('audio').protocol).toBe('');
    socket('audio').simulateClose(); await settle();
    expect(posts).toBe(0); expect(notify).not.toHaveBeenCalled();
  });

  it('an initial keyless HTTP refusal does not claim or notify', async () => {
    const transport = await import('../../transport/ws-client');
    const { apiFetch } = await import('../../api/api-fetch');
    const notify = vi.fn(); transport.onMessage(notify); invalid = true;
    expect((await apiFetch('/api/v1/commands', { method: 'POST', body: '{}' })).status).toBe(403);
    expect(posts).toBe(0); expect(notify).not.toHaveBeenCalled();
  });

  it.each([
    { 'x-rigplane-controller': KEY1 },
    new Headers({ 'X-RigPlane-Controller': KEY1 }),
    [['X-RigPlane-Controller', KEY1]] as [string, string][],
  ])('replaces the stale caller header on retry (%j)', async headers => {
    mode = 'local';
    await rig();
    const { apiFetch } = await import('../../api/api-fetch');
    invalid = true;
    const operation = apiFetch('/api/v1/managed-transmit', { headers });
    await settle(); socket('ws').simulateOpen(); await operation;
    expect(reads).toEqual([KEY1, KEY2]); expect(posts).toBe(2);
  });

  it('keeps an unrelated HTTP 403 untouched without a claim or notification', async () => {
    const env = await rig();
    const { apiFetch } = await import('../../api/api-fetch');
    vi.mocked(fetch).mockResolvedValueOnce(reply(hostWire.controllerTxRefusal, 403));
    const response = await apiFetch('/api/v1/managed-transmit');
    expect(response.status).toBe(403); expect(await response.json()).toEqual(hostWire.controllerTxRefusal);
    expect(posts).toBe(1); expect(env.notices).toEqual([]);
  });

  it('retries a refused initial control upgrade before bootstrap becomes ready, silently', async () => {
    const { runtime } = await import('../../runtime/frontend-runtime');
    const transport = await import('../../transport/ws-client');
    const notices: string[] = [];
    transport.onMessage(message => { if (message.type === 'notification') notices.push(String(message.code)); });
    const boot = runtime.bootstrap();
    await settle(); invalid = true; socket('ws').simulateClose(); await settle();
    expect(posts).toBe(2); expect(notices).toEqual([]);
    expect(socket('ws').protocol).toBe(token(KEY2));
    socket('ws').simulateOpen(); cleanup = await boot;
    expect(notices).toEqual([]);
  });

  it('reports a refused fresh-key control retry once and terminates bootstrap', async () => {
    const { runtime } = await import('../../runtime/frontend-runtime');
    const transport = await import('../../transport/ws-client');
    const notices: string[] = [];
    transport.onMessage(message => { if (message.type === 'notification') notices.push(String(message.code)); });
    const boot = runtime.bootstrap();
    const failed = expect(boot).rejects.toMatchObject({ code: 'controller_invalid' });
    await settle(); invalid = true; socket('ws').simulateClose(); await settle();
    expect(posts).toBe(2); expect(notices).toEqual([]);
    socket('ws').simulateClose(); await failed; await settle();
    expect(posts).toBe(2); expect(notices).toEqual(['controllerInvalid']);
  });

  it('a successful audio attach ends the episode so a later stale session can recover', async () => {
    const env = await demand('audio');
    invalid = true; socket('audio').simulateClose(); await settle();
    socket('ws').simulateOpen(); env.publish(); await settle(); socket('audio').simulateOpen();
    socket('audio').simulateClose(); await vi.advanceTimersByTimeAsync(1250);
    invalid = true; socket('audio').simulateClose(); await settle();
    expect(posts).toBe(3); expect(env.notices).toEqual([]);
  });

  it('a session that comes late reaches the audio opened without one (MOR-4646)', async () => {
    mode = 'local'; firstClaimLost = true;
    const env = await rig();
    env.controllerClient.setLateSessionGate(() => true);
    env.runtime.setRxLive(true);
    await settle();
    const keyless = socket('audio');
    keyless.simulateOpen(); await settle();
    expect(keyless.protocol).toBe('');
    await vi.advanceTimersByTimeAsync(2000);
    expect(posts).toBe(2);
    expect(socket('ws').protocol).toBe(token(KEY2));
    socket('ws').simulateOpen(); env.publish(); await settle();
    expect(keyless.readyState).toBe(MockWebSocket.CLOSED);
    expect(socket('audio').protocol).toBe(token(KEY2));
    expect(env.runtime.rxEnabled).toBe(true);
    expect(env.notices).toEqual([]);
  });

  // MOR-5837: an inconclusive probe is no licence to resend the retained key.

  it('an inconclusive probe keeps the retained audio key unsent — another probe is scheduled, not connect()', async () => {
    const env = await demand('audio');
    const audioSockets = () => instances.filter(item => new URL(item.url, 'https://station.test').pathname === '/api/v1/audio');
    const refused = socket('audio');
    gateway = 502;                                    // a gateway answers in the station's place
    refused.simulateClose(); await settle();          // the keyed refusal's probe gets no verdict
    expect(probes).toBe(1); expect(posts).toBe(1); expect(env.notices).toEqual([]);
    expect(audioSockets()).toHaveLength(2);
    // Past its backoff the manager asks the station again; it does not connect
    // with the retained key, which the station may already have dropped.
    await vi.advanceTimersByTimeAsync(1000);
    expect(probes).toBe(2);
    expect(audioSockets()).toHaveLength(2);
    expect(posts).toBe(1); expect(env.notices).toEqual([]);
    // The station answers and still holds the grant: only now does the audio
    // upgrade go out, with the same key, and nothing was reported.
    gateway = null;
    await vi.advanceTimersByTimeAsync(6000);
    expect(probes).toBe(3);
    const fresh = socket('audio');
    expect(fresh).not.toBe(refused);
    expect(fresh.protocol).toBe(token(KEY1));
    fresh.simulateOpen(); await settle();
    expect(env.runtime.rxEnabled).toBe(true);
    expect(posts).toBe(1); expect(env.notices).toEqual([]);
  });

  it('only producer-owned closed controller codes survive HTTP parsing', async () => {
    const { ControllerClientError } = await import('../../transport/controller-client');
    expect(await ControllerClientError.fromResponse(reply(hostWire.controllerBusyRefusal, 403)))
      .toBeInstanceOf(ControllerClientError);
    expect((await ControllerClientError.fromResponse(reply(hostWire.controllerInvalidRefusal, 403)))?.code)
      .toBe('controller_invalid');
    expect(await ControllerClientError.fromResponse(reply({ error: 'unrelated_error' }, 403))).toBeNull();
    expect(await ControllerClientError.fromResponse(reply({ code: 'controller_busy' }, 403))).toBeNull();
  });
});

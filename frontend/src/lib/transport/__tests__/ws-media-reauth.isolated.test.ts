/**
 * MOR-5728 channel policy probes. Production runtime + resource retirement replay:
 * audio-manager-reauth.isolated.test.ts; paired Python handler replay:
 * tests/test_web_controller.py::test_reauth_controller_and_media_documents.
 * MOR-5837: the same gate also runs BEFORE a reconnect re-sends a stored grant.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import hostWire from '../../../../../tests/fixtures/host-api-v3-wire.json';
import { MockWebSocket, instances } from './support/fake-ws-backend';

class ControllerSocket extends MockWebSocket {
  protocol: string;
  constructor(url: string, readonly protocols: string[] = []) {
    super(url);
    this.protocol = protocols[0] ?? '';
  }
}

const KEY1 = 'a'.repeat(64);
const KEY2 = 'b'.repeat(64);
const KEY3 = 'c'.repeat(64);
const token = (key: string) => `rigplane-controller-v1.${key}`;
/** The grant every socket so far put on the wire, in opening order. */
const carried = () => instances.map((socket) => (socket as ControllerSocket).protocols[0]);

describe('media channel keyed-refusal re-auth (MOR-5728), local mode', () => {
  let controllerClient: typeof import('../controller-client')['controllerClient'];
  let WsChannel: typeof import('../ws-client')['WsChannel'];
  let issued: string[];
  let posts: number;
  /** The key the station holds a session for; any other credential is refused. */
  let live: string | null;
  /** Core is down (a restart in progress): nothing answers the page. */
  let down: boolean;

  beforeEach(async () => {
    vi.resetModules(); vi.useFakeTimers(); instances.length = 0;
    vi.stubGlobal('WebSocket', ControllerSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
    issued = [KEY1, KEY2, KEY3];
    posts = 0;
    live = null;
    down = false;
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (down) throw new TypeError('Failed to fetch');
      if (_url === '/api/v1/managed-transmit') {
        return new Headers(init?.headers).get('X-RigPlane-Controller') === live
          ? new Response('{}', { status: 200 })
          : new Response(JSON.stringify(hostWire.controllerInvalidRefusal), { status: 403 });
      }
      if (init?.method === 'POST') {
        posts += 1;
        const key = issued[posts - 1] ?? issued[issued.length - 1];
        live = key;
        return new Response(JSON.stringify(
          { controller_key: key, generation: posts, ttl_ms: 6000, heartbeat_ms: 2000 },
        ), { status: 201 });
      }
      return new Response(JSON.stringify(
        { protocol_version: 1, mode: 'local', state: 'idle' },
      ), { status: 200 });
    }));
    ({ controllerClient } = await import('../controller-client'));
    ({ WsChannel } = await import('../ws-client'));
  });
  afterEach(async () => {
    await controllerClient.release();
    vi.useRealTimers(); vi.unstubAllGlobals(); vi.resetModules();
  });

  /** Control connected (the session's primary) + scope connected on KEY1. */
  async function bringUp() {
    const control = new WsChannel();
    const scope = new WsChannel(false);
    const refusal: (string | null)[] = [];
    scope.onKeyedRefusal((reason) => refusal.push(reason));
    await controllerClient.prepare();
    control.connect('wss://station.test/api/v1/ws');
    await vi.advanceTimersByTimeAsync(0);
    const primary = instances.at(-1)! as ControllerSocket;
    expect(primary.protocols).toEqual([token(KEY1)]);
    primary.simulateOpen();
    scope.connect('wss://station.test/api/v1/scope');
    await vi.advanceTimersByTimeAsync(0);
    const first = instances.at(-1)! as ControllerSocket;
    expect(first).not.toBe(primary);
    expect(first.protocols).toEqual([token(KEY1)]);
    first.simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(scope.state).toBe('connected');
    return { control, scope, refusal };
  }

  it('re-claims once after a keyed refusal and retries with the fresh key; success shows no message', async () => {
    const { scope, refusal } = await bringUp();
    expect(posts).toBe(1);
    // Mid-session drop: the ordinary reconnect probes the CURRENT key, finds it
    // live and takes it.
    instances.at(-1)!.simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    const retried = instances.at(-1)! as ControllerSocket;
    expect(retried.protocols).toEqual([token(KEY1)]);
    expect(retried.url).not.toContain(KEY1);
    // The session dies between that probe and the upgrade: the station refuses
    // the key at the upgrade (the anonymous 1006 a browser reports for an HTTP
    // 403 handshake refusal).
    live = null;
    retried.simulateClose();
    await vi.advanceTimersByTimeAsync(0);
    // Exactly ONE re-claim, and the control channel re-attached with the
    // fresh key so the new session has its primary.
    expect(posts).toBe(2);
    const freshPrimary = instances.at(-1)! as ControllerSocket;
    expect(freshPrimary.protocols).toEqual([token(KEY2)]);
    freshPrimary.simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    // The scope retry carries the FRESH key, never the refused one.
    const scopeRetry = instances.at(-1)! as ControllerSocket;
    expect(scopeRetry).not.toBe(freshPrimary);
    expect(scopeRetry.protocols).toEqual([token(KEY2)]);
    scopeRetry.simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(scope.state).toBe('connected');
    expect(refusal).toEqual([]);
  });

  it('403 then 403: the failed retry is reported once (no reason given) and never re-claims again', async () => {
    const { refusal } = await bringUp();
    instances.at(-1)!.simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    live = null;                                     // the session died after the reconnect's probe
    instances.at(-1)!.simulateClose();               // first keyed refusal
    await vi.advanceTimersByTimeAsync(0);
    expect(posts).toBe(2);
    (instances.at(-1)! as ControllerSocket).simulateOpen();   // fresh primary
    await vi.advanceTimersByTimeAsync(0);
    const scopeRetry = instances.at(-1)! as ControllerSocket;
    expect(scopeRetry.protocols).toEqual([token(KEY2)]);
    scopeRetry.simulateClose();                      // the one retry also refused
    await vi.advanceTimersByTimeAsync(0);
    expect(refusal).toEqual([null]);
    // The ordinary backoff keeps trying, quietly, without another re-claim
    // and without another message. (Stay under the 6 s heartbeat-absence
    // watchdog: no mock server answers the heartbeats here.)
    await vi.advanceTimersByTimeAsync(2100);
    const again = instances.at(-1)! as ControllerSocket;
    expect(again).not.toBe(scopeRetry);
    expect(again.url).toContain('/api/v1/scope');
    again.simulateClose();
    await vi.advanceTimersByTimeAsync(0);
    expect(posts).toBe(2);
    expect(refusal).toEqual([null]);
  });

  // MOR-5837: a refused WebSocket upgrade is an error in the station's log and
  // in the remote-access edge, while the browser hands the page only an
  // anonymous 1006. A reconnect that would re-send a stored grant therefore
  // probes it first and re-claims a session the station no longer holds.

  it('MOR-5837: a reconnect probes the stored key first — an expired session is re-claimed before any refused upgrade', async () => {
    const { control, scope, refusal } = await bringUp();
    // No heartbeat reached the station (a suspended page): it forgot the session
    // and aborted the spectrum channel. The control channel's own close is still
    // queued behind it, so the page still believes in the stored key.
    live = null;
    instances[1].simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    // The forgotten key never reached the wire. Exactly one re-claim, and the
    // re-auth cascade re-attached the control channel with the fresh key first.
    expect(posts).toBe(2);
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY2)]);
    expect(instances[2].url).toContain('/api/v1/ws');
    instances[2].simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY2), token(KEY2)]);
    expect(instances[3].url).toContain('/api/v1/scope');
    instances[3].simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(control.state).toBe('connected');
    expect(scope.state).toBe('connected');
    expect(refusal).toEqual([]);
  });

  it('MOR-5837: after a station restart the first retry that reaches the new Core re-claims instead of presenting the forgotten key', async () => {
    // The page holds KEY1 with its control socket still connecting when Core exits.
    await controllerClient.prepare();
    const control = new WsChannel();
    control.connect('wss://station.test/api/v1/ws');
    await vi.advanceTimersByTimeAsync(0);
    down = true;
    instances[0].simulateClose();                    // close before open: the grant is kept
    await vi.advanceTimersByTimeAsync(1250);
    // Nothing answers the probes, and the retry itself never reaches Core.
    expect(carried()).toEqual([token(KEY1), token(KEY1)]);
    instances[1].simulateClose();
    // Core is back within the 6 s heartbeat-absence watchdog; it holds no session.
    down = false;
    live = null;
    await vi.advanceTimersByTimeAsync(2500);
    expect(posts).toBe(2);
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY2)]);
    expect(instances[2].url).toContain('/api/v1/ws');
    instances[2].simulateOpen();
    expect(control.state).toBe('connected');
  });

  it('the first connect before the key exists stays silent and claims nothing', async () => {
    const scope = new WsChannel(false);
    const refusal = vi.fn();
    scope.onKeyedRefusal(refusal);
    scope.connect('wss://station.test/api/v1/scope');   // no prepare: no key yet
    await vi.advanceTimersByTimeAsync(0);
    const first = instances.at(-1)! as ControllerSocket;
    expect(first.protocols).toEqual([]);                // keyless
    first.simulateClose();                              // refused before any key existed
    await vi.advanceTimersByTimeAsync(0);
    expect(refusal).not.toHaveBeenCalled();
    expect(posts).toBe(0);
    expect(scope.keyedRefusalOwned).toBe(false);
    scope.disconnect();
  });

  it('concurrent re-claims join the one in-flight claim', async () => {
    await controllerClient.prepare();
    expect(posts).toBe(1);
    await Promise.all([controllerClient.reacquire(), controllerClient.reacquire()]);
    expect(posts).toBe(2);
    expect(controllerClient.protocols()).toEqual([token(KEY2)]);
  });
});

describe('media channel keyed-refusal re-auth (MOR-5728), remote mode', () => {
  let controllerClient: typeof import('../controller-client')['controllerClient'];
  let WsChannel: typeof import('../ws-client')['WsChannel'];
  let posts: number;
  let refuseClaim: string | null;
  /** The key the station issues on the Nth claim. */
  let issued: string[];
  /** False once the station let the session go: its status is no longer `held`. */
  let held: boolean;

  beforeEach(async () => {
    vi.resetModules(); vi.useFakeTimers(); instances.length = 0;
    vi.stubGlobal('WebSocket', ControllerSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
    posts = 0;
    refuseClaim = null;
    issued = [KEY1, KEY1];
    held = true;
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts += 1;
        if (refuseClaim !== null) {
          return new Response(JSON.stringify({ error: refuseClaim }), { status: 409 });
        }
        return new Response(JSON.stringify(
          { controller_key: issued[posts - 1] ?? KEY1, generation: posts, ttl_ms: 6000, heartbeat_ms: 2000 },
        ), { status: 201 });
      }
      return new Response(JSON.stringify({
        ...hostWire[held ? 'controllerStatusRemoteHeld' : 'controllerStatusRemoteIdle'],
        generation: posts,
      }), { status: 200 });
    }));
    ({ controllerClient } = await import('../controller-client'));
    ({ WsChannel } = await import('../ws-client'));
  });
  afterEach(async () => {
    await controllerClient.release().catch(() => {});
    vi.useRealTimers(); vi.unstubAllGlobals(); vi.resetModules();
  });

  it('does not re-claim a healthy remote grant on a transient media close, even if replacement would be busy', async () => {
    const control = new WsChannel();
    const scope = new WsChannel(false);
    const refusal = vi.fn(); scope.onKeyedRefusal(refusal);
    await controllerClient.prepare();
    control.connect('wss://station.test/api/v1/ws'); await vi.advanceTimersByTimeAsync(0);
    const primary = instances.at(-1)!; primary.simulateOpen();
    scope.connect('wss://station.test/api/v1/scope'); await vi.advanceTimersByTimeAsync(0);
    const first = instances.at(-1)!; first.simulateOpen(); first.simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    refuseClaim = 'controller_busy';
    instances.at(-1)!.simulateClose(); await vi.advanceTimersByTimeAsync(0);
    expect(posts).toBe(1); expect(refusal).not.toHaveBeenCalled();
    expect(primary.readyState).toBe(MockWebSocket.OPEN);
    expect(controllerClient.protocols()).toEqual([token(KEY1)]);
    const count = primary.sent.length;
    await vi.advanceTimersByTimeAsync(1000);
    expect(primary.sent.length).toBeGreaterThan(count);
    control.disconnect(); scope.disconnect();
  });

  it('MOR-5837: a reconnect probes the grant first — a session the station no longer holds is re-claimed before any refused upgrade', async () => {
    issued = [KEY1, KEY2];
    const control = new WsChannel();
    const scope = new WsChannel(false);
    const refusal = vi.fn(); scope.onKeyedRefusal(refusal);
    await controllerClient.prepare();
    control.connect('wss://station.test/api/v1/ws'); await vi.advanceTimersByTimeAsync(0);
    (instances.at(-1)! as ControllerSocket).simulateOpen();
    scope.connect('wss://station.test/api/v1/scope'); await vi.advanceTimersByTimeAsync(0);
    const first = instances.at(-1)! as ControllerSocket; first.simulateOpen(); first.simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    // The session is held: the probe passes and the reconnect carries the SAME grant.
    const retried = instances.at(-1)! as ControllerSocket;
    expect(retried.protocols).toEqual([token(KEY1)]);
    expect(posts).toBe(1);
    retried.simulateOpen();
    // No heartbeat reached the station: it let the session go and dropped the
    // spectrum channel. The control channel's close is still queued behind it.
    held = false;
    retried.simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    // Exactly one re-claim, and the forgotten grant never reached the wire
    // again: the control channel re-attached with the fresh key first.
    expect(posts).toBe(2);
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY1), token(KEY2)]);
    expect(instances[3].url).toContain('/api/v1/ws');
    (instances[3] as ControllerSocket).simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY1), token(KEY2), token(KEY2)]);
    expect(instances[4].url).toContain('/api/v1/scope');
    (instances[4] as ControllerSocket).simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(control.state).toBe('connected');
    expect(scope.state).toBe('connected');
    expect(refusal).not.toHaveBeenCalled();
    control.disconnect(); scope.disconnect();
  });

});

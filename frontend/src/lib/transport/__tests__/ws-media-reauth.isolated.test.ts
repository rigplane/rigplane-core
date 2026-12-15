/**
 * MOR-5728: a keyed media channel (scope) refused at the upgrade — the
 * station's HTTP 403 reaches page script only as an anonymous 1006 pre-open
 * close — re-claims the session ONCE through the control channel's own claim
 * path (`controllerClient.reacquire`, the same GET + POST /api/v1/controller
 * the control socket uses) and retries the connect ONCE with the FRESH key.
 * Only the failed retry (or a refused re-claim) is reported, once per
 * episode. A keyless first attempt (the page opens the spectrum before the
 * key exists) stays silent.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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

describe('media channel keyed-refusal re-auth (MOR-5728), local mode', () => {
  let controllerClient: typeof import('../controller-client')['controllerClient'];
  let WsChannel: typeof import('../ws-client')['WsChannel'];
  let issued: string[];
  let posts: number;

  beforeEach(async () => {
    vi.resetModules(); vi.useFakeTimers(); instances.length = 0;
    vi.stubGlobal('WebSocket', ControllerSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
    issued = [KEY1, KEY2, KEY3];
    posts = 0;
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts += 1;
        const key = issued[posts - 1] ?? issued[issued.length - 1];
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
    // Mid-session drop: the ordinary reconnect takes the CURRENT key.
    instances.at(-1)!.simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    const retried = instances.at(-1)! as ControllerSocket;
    expect(retried.protocols).toEqual([token(KEY1)]);
    expect(retried.url).not.toContain(KEY1);
    // The station refuses that stale key at the upgrade (the anonymous 1006
    // a browser reports for an HTTP 403 handshake refusal).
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

  beforeEach(async () => {
    vi.resetModules(); vi.useFakeTimers(); instances.length = 0;
    vi.stubGlobal('WebSocket', ControllerSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
    posts = 0;
    refuseClaim = null;
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts += 1;
        if (refuseClaim !== null) {
          return new Response(JSON.stringify({ error: refuseClaim }), { status: 409 });
        }
        return new Response(JSON.stringify(
          { controller_key: KEY1, generation: posts, ttl_ms: 6000, heartbeat_ms: 2000 },
        ), { status: 201 });
      }
      return new Response(JSON.stringify(
        { protocol_version: 1, mode: 'remote', state: 'idle' },
      ), { status: 200 });
    }));
    ({ controllerClient } = await import('../controller-client'));
    ({ WsChannel } = await import('../ws-client'));
  });
  afterEach(async () => {
    await controllerClient.release().catch(() => {});
    vi.useRealTimers(); vi.unstubAllGlobals(); vi.resetModules();
  });

  it('a refused re-claim reports the station\'s closed refusal code, without a retry', async () => {
    const control = new WsChannel();
    const scope = new WsChannel(false);
    const refusal: (string | null)[] = [];
    scope.onKeyedRefusal((reason) => refusal.push(reason));
    const notices: string[] = [];
    control.onMessage((m) => { if (m.type === 'notification') notices.push(String(m.code)); });
    await controllerClient.prepare();
    control.connect('wss://station.test/api/v1/ws');
    await vi.advanceTimersByTimeAsync(0);
    const primary = instances.at(-1)! as ControllerSocket;
    expect(primary.protocols).toEqual([token(KEY1)]);
    primary.simulateOpen();
    scope.connect('wss://station.test/api/v1/scope');
    await vi.advanceTimersByTimeAsync(0);
    const first = instances.at(-1)! as ControllerSocket;
    first.simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(scope.state).toBe('connected');
    // Mid-session drop, then the station refuses the stale key; the
    // re-claim is refused too — the exclusive grant is held elsewhere.
    first.simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    const retried = instances.at(-1)! as ControllerSocket;
    expect(retried.protocols).toEqual([token(KEY1)]);
    refuseClaim = 'controller_busy';
    retried.simulateClose();
    await vi.advanceTimersByTimeAsync(0);
    expect(posts).toBe(2);                            // exactly ONE re-claim
    expect(refusal).toEqual(['controller_busy']);     // the server's own code
    // The retry never ran (no fresh key), and the remote-mode loss toast did
    // NOT fire: nothing was reported lost — the refusal carries the truth.
    expect(instances.at(-1)).toBe(retried);
    expect(notices).toEqual([]);
  });
});

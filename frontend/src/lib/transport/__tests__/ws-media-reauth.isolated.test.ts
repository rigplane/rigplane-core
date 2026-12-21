/**
 * MOR-5728 channel policy probes. Production runtime + resource retirement replay:
 * audio-manager-reauth.isolated.test.ts; paired Python handler replay:
 * tests/test_web_controller.py::test_reauth_controller_and_media_documents.
 * MOR-5837: the same gate also runs BEFORE a reconnect re-sends a stored grant, an
 * unanswered probe is no verdict, and the status read validates a presented key
 * (paired: tests/test_web_controller.py::test_status_read_refuses_a_stale_key_at_the_same_generation).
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

/** What the page gets while the station is away: no answer, or a gateway's error. */
const OUTAGES = [
  { flavour: 'nothing answers', answer: 'down' },
  { flavour: 'a gateway answers 502', answer: 502 },
  { flavour: 'a gateway answers 503', answer: 503 },
] as const;
type Outage = (typeof OUTAGES)[number]['answer'];

const scopeSubscription = {
  type: 'subscribe', sourceId: 'radio', receiver: 0,
  view: { startHz: 14_000_000, endHz: 14_100_000 }, width: 1024, maxFps: 15,
};

afterEach(() => { vi.restoreAllMocks(); });

async function refuseInFlightScopeUpgrade(revoke: () => void) {
  vi.spyOn(Math, 'random').mockReturnValue(0);
  instances[1].simulateClose();
  // First reconnect: 1,000 ms base × 0.8 jitter (ws-client.ts:73,93–95).
  await vi.advanceTimersByTimeAsync(800);
  // One controller status read, one claim and one successful keyed probe.
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY1)]);
  const retried = instances[2];
  expect(retried.url).toContain('/api/v1/scope');
  expect(retried.readyState).toBe(MockWebSocket.CONNECTING);
  revoke();
  // The primary's close is still queued. The scope's HTTP 403 surfaces as a
  // pre-open 1006 with no reason, while the browser still sees primary A open.
  expect(instances[0].readyState).toBe(MockWebSocket.OPEN);
  retried.simulateClose(1006, '', false);
}

async function openReplacementPrimary() {
  // Allow the next scope backoff slot: 2,000 ms × 0.8 = 1,600 ms.
  await vi.advanceTimersByTimeAsync(1600);
  // Two original sockets, the refused scope upgrade and only the new primary.
  expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY1), token(KEY2)]);
  expect(instances[3].url).toContain('/api/v1/ws');
  instances[3].simulateOpen();
  // Acknowledge the opening heartbeat so the 6 s watchdog can't end the
  // replacement session during the terminal check's 5,600 ms observation.
  instances[3].simulateMessage(JSON.stringify({ type: 'controller_heartbeat', generation: 2 }));
  await vi.advanceTimersByTimeAsync(0);
  expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY1), token(KEY2), token(KEY2)]);
  expect(instances[4].url).toContain('/api/v1/scope');
  return instances[4];
}

async function holdScopeProbe() {
  vi.spyOn(Math, 'random').mockReturnValue(0);
  const fetcher = vi.mocked(fetch);
  const station = fetcher.getMockImplementation()!;
  let finish!: () => void;
  const delayed = new Promise<void>((resolve) => { finish = resolve; });
  fetcher.mockImplementationOnce(async (url, init) => {
    const response = await station(url, init);     // station validates KEY1 now
    await delayed;                                // browser gets that verdict later
    return response;
  });
  instances[1].simulateClose();
  // First reconnect: 1,000 ms base × 0.8. The third fetch is the pending probe.
  await vi.advanceTimersByTimeAsync(800);
  expect(fetcher).toHaveBeenCalledTimes(3);
  expect(new Headers(fetcher.mock.calls[2][1]?.headers).get('X-RigPlane-Controller')).toBe(KEY1);
  expect(carried()).toEqual([token(KEY1), token(KEY1)]);
  return finish;
}

describe('media channel keyed-refusal re-auth (MOR-5728), local mode', () => {
  let controllerClient: typeof import('../controller-client')['controllerClient'];
  let WsChannel: typeof import('../ws-client')['WsChannel'];
  let issued: string[];
  let posts: number;
  /** The key the station holds a session for; any other credential is refused. */
  let live: string | null;
  let outage: Outage | null;

  beforeEach(async () => {
    vi.resetModules(); vi.useFakeTimers(); instances.length = 0;
    vi.stubGlobal('WebSocket', ControllerSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
    issued = [KEY1, KEY2, KEY3];
    posts = 0;
    live = null;
    outage = null;
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') posts += 1;
      if (outage === 'down') throw new TypeError('Failed to fetch');
      if (outage !== null) return new Response('{}', { status: outage });
      if (_url === '/api/v1/managed-transmit') {
        return new Headers(init?.headers).get('X-RigPlane-Controller') === live
          ? new Response('{}', { status: 200 })
          : new Response(JSON.stringify(hostWire.controllerInvalidRefusal), { status: 403 });
      }
      if (init?.method === 'POST') {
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

  it('403 then 403: the failed retry is reported once (no reason given), re-claims no more and stops retrying', async () => {
    const { scope, refusal } = await bringUp();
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
    // MOR-5837: that report ends the episode. The channel does not send the
    // refused upgrade again and again behind the message: it stops and stays
    // stopped — no further socket, no further re-claim, no further message.
    // (Every window here stays under the 6 s heartbeat-absence watchdog: no
    // mock server answers the heartbeats.)
    const sent = carried();
    await vi.advanceTimersByTimeAsync(3000);
    expect(carried()).toEqual(sent);
    expect(scope.state).toBe('disconnected');
    expect(posts).toBe(2);
    expect(refusal).toEqual([null]);
    // An explicit connect — the owner rebinding its channel after a resource
    // restart — still gets its one upgrade. A refusal of that attempt belongs
    // to the same episode: neither re-claimed nor reported again, then stopped.
    scope.connect('wss://station.test/api/v1/scope');
    await vi.advanceTimersByTimeAsync(0);
    const again = instances.at(-1)! as ControllerSocket;
    expect(again.protocols).toEqual([token(KEY2)]);
    again.simulateClose();
    await vi.advanceTimersByTimeAsync(2500);
    expect(carried()).toEqual([...sent, token(KEY2)]);
    expect(scope.state).toBe('disconnected');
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

  it('MOR-5837: a grant that was valid at probe time and is revoked before the scope upgrade recovers', async () => {
    const { control, scope, refusal } = await bringUp();
    scope.setSubscribeMessage(scopeSubscription);
    scope.sendRaw(scopeSubscription);
    expect(instances[1].sent).toEqual([JSON.stringify(scopeSubscription)]);
    await refuseInFlightScopeUpgrade(() => { live = null; });
    const retry = await openReplacementPrimary();
    retry.simulateOpen();
    expect(control.state).toBe('connected');
    expect(scope.state).toBe('connected');
    expect(retry.sent).toEqual([JSON.stringify(scopeSubscription)]);
    expect(posts).toBe(2);                           // initial claim + one re-claim
    expect(refusal).toEqual([]);
  });

  it('MOR-5837: a refused in-flight upgrade does not leave the channel permanently down without a notice', async () => {
    const { scope, refusal } = await bringUp();
    await refuseInFlightScopeUpgrade(() => { live = null; });
    const retry = await openReplacementPrimary();
    retry.simulateClose(1006, '', false);            // the station also refuses the retry on KEY2
    // Three backoff slots at minimum jitter: (1,000 + 2,000 + 4,000) × 0.8.
    await vi.advanceTimersByTimeAsync(5600);
    // After the one retry fails, the contract is terminal (ws-client.ts:604–609).
    // The null refusal produces the reconnect notice (scope-controller.svelte.ts:403–410).
    expect(scope.state).toBe('disconnected');
    expect(refusal).toEqual([null]);
    expect(posts).toBe(2);                           // initial claim + the only re-claim
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY1), token(KEY2), token(KEY2)]);
  });

  it('MOR-5837: a primary loss already observed while the probe is pending wins', async () => {
    const { control, scope } = await bringUp();
    const finish = await holdScopeProbe();
    live = null;
    instances[0].simulateClose();
    finish();
    // Let the late verdict settle through the next backoff slot (2,000 ms × 0.8).
    await vi.advanceTimersByTimeAsync(1600);
    expect(posts).toBe(2);                           // initial claim + local loss re-claim
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY2)]);
    expect(instances[2].url).toContain('/api/v1/ws');
    instances[2].simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY2), token(KEY2)]);
    expect(instances[3].url).toContain('/api/v1/scope');
    instances[3].simulateOpen();
    expect(control.state).toBe('connected');
    expect(scope.state).toBe('connected');
  });

  it.each(OUTAGES)('MOR-5837: after a station restart, while $flavour the stored grant is neither sent nor dropped', async ({ answer }) => {
    // The page holds KEY1 with its control socket still connecting when Core exits.
    await controllerClient.prepare();
    const control = new WsChannel();
    const notices: unknown[] = [];
    control.onMessage((m) => { if (m.type === 'notification') notices.push(m); });
    control.connect('wss://station.test/api/v1/ws');
    await vi.advanceTimersByTimeAsync(0);
    outage = answer;
    instances[0].simulateClose();                    // close before open: the grant is kept
    await vi.advanceTimersByTimeAsync(1250);
    // The probes got no answer, so there is no verdict: the stored key never
    // reached the wire again, nothing was re-claimed, nothing was reported, and
    // the page keeps asking.
    expect(carried()).toEqual([token(KEY1)]);
    expect(posts).toBe(1);
    expect(controllerClient.protocols()).toEqual([token(KEY1)]);
    expect(control.state).toBe('disconnected');
    expect(notices).toEqual([]);
    // Core is back within the 6 s heartbeat-absence watchdog; it holds no session.
    outage = null;
    live = null;
    await vi.advanceTimersByTimeAsync(2500);
    // The next probe is answered — refused — and exactly one re-claim follows,
    // with the fresh key.
    expect(posts).toBe(2);
    expect(carried()).toEqual([token(KEY1), token(KEY2)]);
    expect(instances[1].url).toContain('/api/v1/ws');
    instances[1].simulateOpen();
    expect(control.state).toBe('connected');
  });

  it.each(OUTAGES)('MOR-5837: a reconnect probe that gets no answer ($flavour) holds the upgrade and keeps the grant until the station answers', async ({ answer }) => {
    const { control, scope, refusal } = await bringUp();
    outage = answer;
    instances[1].simulateClose();                    // the spectrum channel drops mid-session
    await vi.advanceTimersByTimeAsync(1250);
    // No answer, no verdict: nothing was sent with the unprobed key and nothing
    // was re-claimed.
    expect(carried()).toEqual([token(KEY1), token(KEY1)]);
    expect(posts).toBe(1);
    expect(controllerClient.protocols()).toEqual([token(KEY1)]);
    expect(scope.state).toBe('disconnected');
    // The station answers again and confirms the stored key: the SAME grant is used.
    outage = null;
    await vi.advanceTimersByTimeAsync(2500);
    const retried = instances.at(-1)! as ControllerSocket;
    expect(retried.url).toContain('/api/v1/scope');
    expect(retried.protocols).toEqual([token(KEY1)]);
    retried.simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(scope.state).toBe('connected');
    expect(control.state).toBe('connected');
    expect(posts).toBe(1);
    expect(refusal).toEqual([]);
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
  /** Status reads that presented a key: the page's probes. */
  let probes: number;
  let refuseClaim: string | null;
  /** The key the station issues on the Nth claim. */
  let issued: string[];
  /** False once the station let the session go: its status is no longer `held`. */
  let held: boolean;
  /** The key the station holds the remote grant for, and at which generation. */
  let heldKey: string | null;
  let heldGeneration: number;
  let outage: Outage | null;
  /** MOR-5837: the probe is left hanging, or answered with the edge's own 401. */
  let hang: boolean;
  let signInRefused: boolean;

  beforeEach(async () => {
    vi.resetModules(); vi.useFakeTimers(); instances.length = 0;
    vi.stubGlobal('WebSocket', ControllerSocket);
    vi.stubGlobal('location', { protocol: 'https:', host: 'station.test' });
    posts = 0;
    probes = 0;
    refuseClaim = null;
    issued = [KEY1, KEY1];
    held = true;
    heldKey = null;
    heldGeneration = 0;
    outage = null;
    hang = false;
    signInRefused = false;
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      const presented = new Headers(init?.headers).get('X-RigPlane-Controller');
      if (init?.method === 'POST') posts += 1;
      if (presented !== null && init?.method !== 'POST') probes += 1;
      if (signInRefused) return new Response('{}', { status: 401 });
      if (hang) return new Promise<Response>(() => {});
      if (outage === 'down') throw new TypeError('Failed to fetch');
      if (outage !== null) return new Response('{}', { status: outage });
      if (init?.method === 'POST') {
        if (refuseClaim !== null) {
          return new Response(JSON.stringify({ error: refuseClaim }), { status: 409 });
        }
        const key = issued[posts - 1] ?? KEY1;
        held = true;
        heldKey = key;
        heldGeneration = posts;
        return new Response(JSON.stringify(
          { controller_key: key, generation: posts, ttl_ms: 6000, heartbeat_ms: 2000 },
        ), { status: 201 });
      }
      if (init?.method === 'DELETE') {
        held = false;
        heldKey = null;
        return new Response('{}', { status: 200 });
      }
      // MOR-5837: the status read validates a presented key the read-only way.
      // The generation it reports is no proof of the key (the station's counter
      // starts over on a restart).
      if (presented !== null && presented !== heldKey) {
        return new Response(JSON.stringify(hostWire.controllerInvalidRefusal), { status: 403 });
      }
      return new Response(JSON.stringify({
        ...hostWire[held ? 'controllerStatusRemoteHeld' : 'controllerStatusRemoteIdle'],
        generation: heldGeneration,
      }), { status: 200 });
    }));
    ({ controllerClient } = await import('../controller-client'));
    ({ WsChannel } = await import('../ws-client'));
  });
  afterEach(async () => {
    await controllerClient.release().catch(() => {});
    vi.useRealTimers(); vi.unstubAllGlobals(); vi.resetModules();
  });

  /**
   * Advance fake time while answering the primary's heartbeats the way the
   * station does: without an answer the page drops the grant after 6 s.
   */
  async function stationTime(primary: ControllerSocket, generation: number, ms: number) {
    let answered = 0;
    for (let waited = 0; waited < ms; waited += 500) {
      await vi.advanceTimersByTimeAsync(Math.min(500, ms - waited));
      const beats = primary.sent.filter((raw) => raw.includes('"controller_heartbeat"')).length;
      for (; answered < beats; answered += 1) {
        primary.simulateMessage(JSON.stringify({ type: 'controller_heartbeat', generation }));
      }
    }
  }

  async function bringUp() {
    issued = [KEY1, KEY2];
    const control = new WsChannel();
    const scope = new WsChannel(false);
    const refusal = vi.fn(); scope.onKeyedRefusal(refusal);
    await controllerClient.prepare();
    control.connect('wss://station.test/api/v1/ws'); await vi.advanceTimersByTimeAsync(0);
    instances[0].simulateOpen();
    scope.connect('wss://station.test/api/v1/scope'); await vi.advanceTimersByTimeAsync(0);
    expect(carried()).toEqual([token(KEY1), token(KEY1)]);
    instances[1].simulateOpen();
    expect(scope.state).toBe('connected');
    return { control, scope, refusal };
  }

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

  it('MOR-5837: a grant that was valid at probe time and is revoked before the scope upgrade recovers', async () => {
    const { control, scope, refusal } = await bringUp();
    scope.setSubscribeMessage(scopeSubscription);
    scope.sendRaw(scopeSubscription);
    expect(instances[1].sent).toEqual([JSON.stringify(scopeSubscription)]);
    await refuseInFlightScopeUpgrade(() => { held = false; heldKey = null; });
    const retry = await openReplacementPrimary();
    retry.simulateOpen();
    expect(control.state).toBe('connected');
    expect(scope.state).toBe('connected');
    expect(retry.sent).toEqual([JSON.stringify(scopeSubscription)]);
    expect(posts).toBe(2);                           // initial claim + one re-claim
    expect(probes).toBe(2);                          // one before dialing A, one after its refusal
    expect(refusal).not.toHaveBeenCalled();
    control.disconnect(); scope.disconnect();
  });

  it('MOR-5837: a refused in-flight upgrade does not leave the channel permanently down without a notice', async () => {
    const { control, scope, refusal } = await bringUp();
    await refuseInFlightScopeUpgrade(() => { held = false; heldKey = null; });
    const retry = await openReplacementPrimary();
    retry.simulateClose(1006, '', false);            // the station also refuses the retry on KEY2
    // Three backoff slots at minimum jitter: (1,000 + 2,000 + 4,000) × 0.8.
    await vi.advanceTimersByTimeAsync(5600);
    // After the one retry fails, the contract is terminal (ws-client.ts:604–609).
    // The null refusal produces the reconnect notice (scope-controller.svelte.ts:403–410).
    expect(scope.state).toBe('disconnected');
    expect(refusal.mock.calls).toEqual([[null]]);
    expect(posts).toBe(2);                           // initial claim + the only re-claim
    expect(probes).toBe(2);                          // confirmation of A and refusal of A
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY1), token(KEY2), token(KEY2)]);
    control.disconnect(); scope.disconnect();
  });

  it('MOR-5837: a primary loss already observed while the probe is pending wins', async () => {
    const { control, scope } = await bringUp();
    const finish = await holdScopeProbe();
    held = false; heldKey = null;
    instances[0].simulateClose();
    finish();
    // Let the late verdict settle through the next backoff slot (2,000 ms × 0.8).
    await vi.advanceTimersByTimeAsync(1600);
    expect(probes).toBe(1);                          // only the now-superseded probe
    expect(posts).toBe(1);                           // only the initial claim
    expect(carried()).toEqual([token(KEY1), token(KEY1)]);
    expect(scope.state).toBe('disconnected');

    // A confirmed exclusive loss waits for an explicit reconnect (ws-client.ts:211–214).
    await controllerClient.prepare();
    control.reconnect(); scope.reconnect();
    await vi.advanceTimersByTimeAsync(0);
    expect(posts).toBe(2);                           // initial claim + explicit reconnect
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY2)]);
    expect(instances[2].url).toContain('/api/v1/ws');
    instances[2].simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY2), token(KEY2)]);
    expect(instances[3].url).toContain('/api/v1/scope');
    instances[3].simulateOpen();
    expect(scope.state).toBe('connected');
    control.disconnect(); scope.disconnect();
  });

  it('MOR-5837: a stale grant the station re-issued at the same generation never passes the probe — it is re-claimed, never sent', async () => {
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
    const retried = instances.at(-1)! as ControllerSocket;
    retried.simulateOpen();
    // Core restarted and another device already holds remote control again. The
    // station's counter started over, so its status shows the generation this
    // page remembers: only validating the key itself says the grant is gone.
    heldKey = 'd'.repeat(64); heldGeneration = 1; held = true;
    refuseClaim = 'controller_busy';
    const sent = carried();
    retried.simulateClose();                         // the station dropped the spectrum channel
    await vi.advanceTimersByTimeAsync(1250);
    // The probe is answered with the refusal for THIS key: one re-claim attempt,
    // its own refusal reported — and the stale grant never reached the wire again.
    expect(carried()).toEqual(sent);
    expect(posts).toBe(2);
    expect(refusal).toHaveBeenCalledWith('controller_busy');
    control.disconnect(); scope.disconnect();
  });

  it.each(OUTAGES)('MOR-5837: while $flavour the remote grant is kept — no re-claim, no upgrade, no message — and used once the station answers', async ({ answer }) => {
    const control = new WsChannel();
    const scope = new WsChannel(false);
    const refusal = vi.fn(); scope.onKeyedRefusal(refusal);
    await controllerClient.prepare();
    control.connect('wss://station.test/api/v1/ws'); await vi.advanceTimersByTimeAsync(0);
    const primary = instances.at(-1)! as ControllerSocket; primary.simulateOpen();
    scope.connect('wss://station.test/api/v1/scope'); await vi.advanceTimersByTimeAsync(0);
    const first = instances.at(-1)! as ControllerSocket; first.simulateOpen(); first.simulateClose();
    await vi.advanceTimersByTimeAsync(1250);
    const retried = instances.at(-1)! as ControllerSocket;
    expect(retried.protocols).toEqual([token(KEY1)]);
    const epoch = controllerClient.epoch;
    outage = answer;
    retried.simulateClose();                         // refused before open while the station cannot answer
    await vi.advanceTimersByTimeAsync(0);
    // The probe got no answer. The exclusive grant is neither dropped for a
    // re-claim nor declared lost, and no message is raised.
    expect(posts).toBe(1);
    expect(controllerClient.epoch).toBe(epoch);
    expect(controllerClient.protocols()).toEqual([token(KEY1)]);
    expect(refusal).not.toHaveBeenCalled();
    expect(primary.readyState).toBe(MockWebSocket.OPEN);
    // It keeps asking on the bounded backoff and sends nothing meanwhile.
    const asked = probes;
    await stationTime(primary, 1, 2500);
    expect(probes).toBeGreaterThan(asked);
    expect(carried()).toEqual([token(KEY1), token(KEY1), token(KEY1)]);
    expect(posts).toBe(1);
    // The station answers and still holds the grant: the SAME key goes out.
    outage = null;
    await stationTime(primary, 1, 5000);
    const resumed = instances.at(-1)! as ControllerSocket;
    expect(resumed).not.toBe(retried);
    expect(resumed.url).toContain('/api/v1/scope');
    expect(resumed.protocols).toEqual([token(KEY1)]);
    expect(posts).toBe(1);
    resumed.simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(scope.state).toBe('connected');
    expect(control.state).toBe('connected');
    expect(refusal).not.toHaveBeenCalled();
    control.disconnect(); scope.disconnect();
  });

  // MOR-5837: recovery must neither hang on a probe that never settles nor
  // retry forever without a word.

  it('MOR-5837: a probe that never settles is cut off at its deadline, and a station that stays silent ends in ONE notice, then silence', async () => {
    const control = new WsChannel();
    const scope = new WsChannel(false);
    const refusal = vi.fn(); scope.onKeyedRefusal(refusal);
    const log = vi.spyOn(console, 'error').mockImplementation(() => {});
    await controllerClient.prepare();
    control.connect('wss://station.test/api/v1/ws'); await vi.advanceTimersByTimeAsync(0);
    const primary = instances.at(-1)! as ControllerSocket; primary.simulateOpen();
    scope.connect('wss://station.test/api/v1/scope'); await vi.advanceTimersByTimeAsync(0);
    const first = instances.at(-1)! as ControllerSocket; first.simulateOpen();
    hang = true;
    first.simulateClose();                           // the spectrum channel drops; from now on no probe settles
    // The reconnect's first probe hangs. Five seconds later it is cut off as no
    // verdict, and the next attempt is scheduled regardless: nothing went out
    // with the unprobed key, nothing was re-claimed, nothing was reported.
    await stationTime(primary, 1, 7000);
    expect(probes).toBe(1);
    await stationTime(primary, 1, 2000);
    expect(probes).toBe(2);
    expect(carried()).toEqual([token(KEY1), token(KEY1)]);
    expect(posts).toBe(1);
    expect(controllerClient.protocols()).toEqual([token(KEY1)]);
    expect(refusal).not.toHaveBeenCalled();
    // The retry window closes: ONE terminal notice — the generic advice, with
    // why it stopped — and one line for the support report.
    for (let waited = 0; waited < 200_000 && refusal.mock.calls.length === 0; waited += 500) {
      await stationTime(primary, 1, 500);
    }
    expect(refusal).toHaveBeenCalledTimes(1);
    expect(refusal.mock.calls[0][1]).toBe('unanswered');
    expect(log.mock.calls.some(([line]) => String(line).includes('recovery stopped: unanswered'))).toBe(true);
    expect(scope.state).toBe('disconnected');
    // The grant is neither dropped for a re-claim nor sent unprobed, and no
    // probe or notice follows: the channel waits for its owner.
    const asked = probes;
    expect(posts).toBe(1);
    expect(carried()).toEqual([token(KEY1), token(KEY1)]);
    expect(controllerClient.protocols()).toEqual([token(KEY1)]);
    expect(primary.readyState).toBe(MockWebSocket.OPEN);
    await stationTime(primary, 1, 30_000);
    expect(probes).toBe(asked);
    expect(refusal).toHaveBeenCalledTimes(1);
    expect(posts).toBe(1);
    log.mockRestore();
    control.disconnect(); scope.disconnect();
  });

  it('MOR-5837: a probe answered with 401 ends recovery at once — ONE notice, no re-claim, no further probe', async () => {
    const control = new WsChannel();
    const scope = new WsChannel(false);
    const refusal = vi.fn(); scope.onKeyedRefusal(refusal);
    const log = vi.spyOn(console, 'error').mockImplementation(() => {});
    await controllerClient.prepare();
    control.connect('wss://station.test/api/v1/ws'); await vi.advanceTimersByTimeAsync(0);
    const primary = instances.at(-1)! as ControllerSocket; primary.simulateOpen();
    scope.connect('wss://station.test/api/v1/scope'); await vi.advanceTimersByTimeAsync(0);
    const first = instances.at(-1)! as ControllerSocket; first.simulateOpen();
    signInRefused = true;                            // the edge in front of the station refuses the page's sign-in
    first.simulateClose();
    await stationTime(primary, 1, 1250);
    // The page's credentials are refused: asking again sends the same ones.
    expect(refusal).toHaveBeenCalledTimes(1);
    expect(refusal.mock.calls[0]).toEqual(["the page's sign-in was refused (HTTP 401)", 'unauthorized']);
    expect(log.mock.calls.some(([line]) => String(line).includes('recovery stopped: unauthorized'))).toBe(true);
    expect(probes).toBe(1);
    expect(posts).toBe(1);
    expect(carried()).toEqual([token(KEY1), token(KEY1)]);
    expect(controllerClient.protocols()).toEqual([token(KEY1)]);
    expect(scope.state).toBe('disconnected');
    await stationTime(primary, 1, 30_000);
    expect(probes).toBe(1);
    expect(refusal).toHaveBeenCalledTimes(1);
    expect(posts).toBe(1);
    log.mockRestore();
    control.disconnect(); scope.disconnect();
  });

  // MOR-5837: a refusal episode that already reported must not outlive the
  // operator's reopen — the station may have dropped the grant since.

  it('MOR-5837: reopening the scope after a reported refusal probes the stored grant again — a stale key is never sent, a new refusal is reported anew', async () => {
    issued = [KEY1, KEY2, KEY3];
    const control = new WsChannel();
    const scope = new WsChannel(false);
    const refusal = vi.fn(); scope.onKeyedRefusal(refusal);
    await controllerClient.prepare();
    control.connect('wss://station.test/api/v1/ws'); await vi.advanceTimersByTimeAsync(0);
    const primary = instances.at(-1)! as ControllerSocket; primary.simulateOpen();
    scope.connect('wss://station.test/api/v1/scope'); await vi.advanceTimersByTimeAsync(0);
    const first = instances.at(-1)! as ControllerSocket; first.simulateOpen();
    // Episode one: the station forgot KEY1, the re-claim got KEY2, and the
    // retry with KEY2 was refused too — reported once, then the channel stopped.
    heldKey = null;
    first.simulateClose();
    await stationTime(primary, 1, 1250);
    expect(posts).toBe(2);
    const second = instances.at(-1)! as ControllerSocket;       // the fresh primary, on KEY2
    expect(second.url).toContain('/api/v1/ws');
    second.simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    const retry = instances.at(-1)! as ControllerSocket;
    expect(retry.url).toContain('/api/v1/scope');
    expect(retry.protocols).toEqual([token(KEY2)]);
    retry.simulateClose();
    await vi.advanceTimersByTimeAsync(0);
    expect(refusal).toHaveBeenCalledTimes(1);
    const sent = carried();
    // The station drops the replacement grant. The operator closes and reopens
    // the spectrum panel.
    heldKey = null;
    scope.disconnect();
    scope.connect('wss://station.test/api/v1/scope');
    await vi.advanceTimersByTimeAsync(0);
    // The reopen is a fresh attempt: the stored grant is probed BEFORE any
    // upgrade. KEY2 never reached the wire again; one re-claim follows, and
    // only the control channel's re-attach went out so far.
    expect(posts).toBe(3);
    const third = instances.at(-1)! as ControllerSocket;
    expect(third).not.toBe(second);
    expect(third.url).toContain('/api/v1/ws');
    expect(carried().slice(sent.length)).toEqual([token(KEY3)]);
    third.simulateOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(carried()).toEqual([...sent, token(KEY3), token(KEY3)]);
    const again = instances.at(-1)! as ControllerSocket;
    expect(again.url).toContain('/api/v1/scope');
    // A refusal of this attempt is a new episode's to report: once, then stopped.
    again.simulateClose();
    await stationTime(third, 3, 2500);
    expect(refusal).toHaveBeenCalledTimes(2);
    expect(carried()).toEqual([...sent, token(KEY3), token(KEY3)]);
    expect(posts).toBe(3);
    expect(scope.state).toBe('disconnected');
    control.disconnect(); scope.disconnect();
  });
});
